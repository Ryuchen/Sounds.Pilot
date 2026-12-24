"""Recruitment eligibility for new business in a provider's current cycle."""
from django.db.models import Exists, F, OuterRef

from stores.context import current_database

from .models import ProviderRegistration, RecruitmentAdmission, RecruitmentResult
from .recruitment_models import IDENTITY_HASH_PATTERN, identity_hash_hex


MISSING_CURRENT_ADMISSION = '本店招聘录取凭证待核对，请完成当前周期录取'


def _applications():
    return ProviderRegistration.objects.filter(recruitment_rule__isnull=False).values(
        'id', 'account_id', 'status', 'recruitment_rule_id', 'recruitment_admission__account_id',
        'recruitment_admission__business_cycle', 'recruitment_admission__assessment_result__application_id',
        'recruitment_admission__assessment_result__position_rule_id',
    )


def _acceptance_error(account, application):
    if application is None:
        return ''
    if (application['status'] != ProviderRegistration.Status.APPROVED
            or application['recruitment_admission__account_id'] != account.pk
            or application['recruitment_admission__business_cycle'] != account.business_cycle
            or application['recruitment_admission__assessment_result__application_id'] != application['id']
            or application['recruitment_admission__assessment_result__position_rule_id'] != application['recruitment_rule_id']):
        return MISSING_CURRENT_ADMISSION
    return ''


def _current_admissions(account_ids):
    return RecruitmentAdmission.objects.filter(account_id__in=account_ids, business_cycle=F('account__business_cycle'))


def _with_original_assessment(admissions, original_hash):
    return admissions.alias(
        assessment_identity_hex=identity_hash_hex('assessment_result__identity_hash'),
        original_identity_hex=identity_hash_hex(original_hash),
    ).filter(
        assessment_identity_hex=F('original_identity_hex'),
        assessment_result__stage=RecruitmentResult.Stage.ASSESSMENT, assessment_result__passed=True,
        **{f'{original_hash}__regex': rf'\A{IDENTITY_HASH_PATTERN}\Z'},
    )


def original_admission_evidence(application):
    admissions = RecruitmentAdmission.objects.filter(
        application=application, account_id=application.account_id,
        application__status=ProviderRegistration.Status.APPROVED,
        admitted_by_id=application.reviewer_id, admitted_at=application.reviewed_at,
        assessment_result__application=application,
        assessment_result__position_rule_id=application.recruitment_rule_id,
        assessment_result__application_revision=application.revision,
    )
    return _with_original_assessment(admissions, 'application__id_number_hash')


def current_readmission_evidence(account_ids):
    admissions = _current_admissions(account_ids).filter(reentry_application__isnull=False,
        account_id=F('reentry_application__account_id'), business_cycle=F('reentry_application__business_cycle'),
        reentry_application__original_application__account_id=F('account_id'),
        reentry_application__original_application__status=ProviderRegistration.Status.APPROVED,
        reentry_application__original_application__revision=F('reentry_application__original_revision'),
        assessment_result__reentry_application_id=F('reentry_application_id'),
        assessment_result__position_rule_id=F('reentry_application__recruitment_rule_id'),
        assessment_result__application_revision=F('reentry_application__revision'),
    )
    return _with_original_assessment(admissions, 'reentry_application__original_application__id_number_hash')


def recruitment_acceptance_error(account):
    if account is None:
        return ''
    if account._state.db != current_database():
        return MISSING_CURRENT_ADMISSION
    application = _applications().filter(account_id=account.pk).first()
    if application is None and _current_admissions([account.pk]).filter(business_cycle=account.business_cycle).exists():
        return MISSING_CURRENT_ADMISSION
    error = _acceptance_error(account, application)
    if error and current_readmission_evidence([account.pk]).filter(business_cycle=account.business_cycle).exists():
        return ''
    return error


def roster_recruitment_errors(accounts):
    database = current_database()
    local_ids = [account.pk for account in accounts if account._state.db == database]
    by_account = {row['account_id']: row for row in _applications().filter(account_id__in=local_ids).order_by()}
    errors = {account.pk: _acceptance_error(account, by_account.get(account.pk))
            if account._state.db == database else MISSING_CURRENT_ADMISSION for account in accounts}
    pending = {account.pk: account.business_cycle for account in accounts
               if account._state.db == database and errors[account.pk]}
    if pending:
        for account_id, cycle in current_readmission_evidence(pending).values_list('account_id', 'business_cycle'):
            if pending[account_id] == cycle:
                errors[account_id] = ''
    # A recorded admission still identifies a recruited account if its application link is missing.
    missing = {account.pk: account.business_cycle for account in accounts
               if account._state.db == database and account.pk not in by_account}
    for account_id, cycle in _current_admissions(missing).values_list('account_id', 'business_cycle'):
        if missing[account_id] == cycle:
            errors[account_id] = MISSING_CURRENT_ADMISSION
    return errors


_ROSTER_ANNOTATIONS = (
    'roster_recruitment_application_id',
    'roster_recruitment_application_account_id',
    'roster_recruitment_application_status',
    'roster_recruitment_rule_id',
    'roster_admission_account_id',
    'roster_admission_business_cycle',
    'roster_assessment_application_id',
    'roster_assessment_position_rule_id',
    'roster_current_admission',
)


def _roster_annotations():
    # Same store-local reads as _applications(), folded into the profile query;
    # one-to-one links keep one row per profile and never touch identity material.
    registration = 'account__provider_registration'
    admission = f'{registration}__recruitment_admission'
    assessment = f'{admission}__assessment_result'
    return {
        'roster_recruitment_application_id': F(f'{registration}__id'),
        'roster_recruitment_application_account_id': F(f'{registration}__account_id'),
        'roster_recruitment_application_status': F(f'{registration}__status'),
        'roster_recruitment_rule_id': F(f'{registration}__recruitment_rule_id'),
        'roster_admission_account_id': F(f'{admission}__account_id'),
        'roster_admission_business_cycle': F(f'{admission}__business_cycle'),
        'roster_assessment_application_id': F(f'{assessment}__application_id'),
        'roster_assessment_position_rule_id': F(f'{assessment}__position_rule_id'),
        # Strict current-cycle admission, matching _current_admissions per profile.
        'roster_current_admission': Exists(RecruitmentAdmission.objects.filter(
            account_id=OuterRef('account_id'), business_cycle=F('account__business_cycle'))),
    }


def annotate_roster_recruitment(profiles):
    """Annotate a profile queryset with the roster eligibility facts it already reads."""
    return profiles.annotate(**_roster_annotations())


def _annotated_application(profile):
    application_id = profile.roster_recruitment_application_id
    rule_id = profile.roster_recruitment_rule_id
    if application_id is None or rule_id is None:
        # _applications() only admits registrations that carry a recruitment rule.
        return None
    return {
        'id': application_id,
        'account_id': profile.roster_recruitment_application_account_id,
        'status': profile.roster_recruitment_application_status,
        'recruitment_rule_id': rule_id,
        'recruitment_admission__account_id': profile.roster_admission_account_id,
        'recruitment_admission__business_cycle': profile.roster_admission_business_cycle,
        'recruitment_admission__assessment_result__application_id': profile.roster_assessment_application_id,
        'recruitment_admission__assessment_result__position_rule_id': profile.roster_assessment_position_rule_id,
    }


def annotated_roster_recruitment_errors(profiles):
    """Roster errors for profiles annotated by annotate_roster_recruitment().

    Verification happens once, within this request's own query: no caching and
    no writes. Unannotated rows or accounts from another store are never waved
    through; they fall back to the original batch checker.
    """
    database = current_database()
    errors, pending, missing, unchecked = {}, {}, {}, []
    for profile in profiles:
        account = profile.account
        if account is None or account._state.db != database or not all(
                hasattr(profile, name) for name in _ROSTER_ANNOTATIONS):
            unchecked.append(account)
            continue
        application = _annotated_application(profile)
        error = _acceptance_error(account, application)
        errors[account.pk] = error
        if error:
            pending[account.pk] = account.business_cycle
        elif application is None and profile.roster_current_admission:
            missing[account.pk] = account.business_cycle
    if unchecked:
        errors.update(roster_recruitment_errors([account for account in unchecked if account is not None]))
        errors.update({None: MISSING_CURRENT_ADMISSION} if any(a is None for a in unchecked) else {})
    if pending:
        for account_id, cycle in current_readmission_evidence(pending).values_list('account_id', 'business_cycle'):
            if pending[account_id] == cycle:
                errors[account_id] = ''
    # Applied after the re-admission rescue, as before: a recorded admission
    # still blocks when the application link itself is missing.
    for account_id in missing:
        errors[account_id] = MISSING_CURRENT_ADMISSION
    return errors
