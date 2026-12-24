# 领航（Pilot）三端

[登录与隔离](AUTHENTICATION.md) · [组件、适配与读态](DESIGN.md)

从仓库根目录执行。Node 22.12+，三端共用 fronted 的 npm 锁文件。

- 安装依赖用 `npm --prefix fronted ci`。五个入口和服务启停见[本机环境](../deploy/README.md)，检查热更新用 `./deploy/dev.sh Verify --hmr`。
- 三端通用控件从 `@pilot/shared/ui` 导入。老板端和陪玩端共用的控件按名称导入，如 `@pilot/shared/ui/button`。后台保留独立样式。用 `./deploy/dev.sh TestFrontend shared/tests/ui-dedup.test.ts` 验证共享入口。
- 按影响验证真实页面及接口。需要时运行 `npm --prefix fronted run typecheck`、`npm --prefix fronted run lint`、`./deploy/dev.sh TestFrontend` 或 `npm --prefix fronted run build`。

[功能 50–52](../docs/development/18-功能状态与验收要求.md)记录缺口，[逐页矩阵](verification-matrix.md)记录证据，[主流程](../docs/development/32-业务开发与验收清单.md)用于签认。

<a id="product"></a>

## 三端产品边界

| 终端 | 用户要完成的事 | 权限边界 |
| --- | --- | --- |
| [老板](../docs/prd/门店.md#身份与权限) | 选服务、付款、确认服务、查退款 | 本店域名，钱包和权益限本店 |
| [陪玩](../docs/prd/履约.md#接单资格) | 接单、服务、逐段报单、查收益与提现 | 本店域名，接单资格由服务端核验 |
| [后台](../docs/prd/门店.md#身份与权限) | 派单、售后、核清账目 | 登录前不预选店，店内操作和平台授权分开 |

后台和陪玩端固定。老板 H5 可独立购买，门店只提交购买申请（`kind=PURCHASE`）；深度定制由平台按定制项目合同流程办理，不在门店购买申请里提交定制。品牌仅作用于老板端，不能改变订单、金额、权限或其他端。币名读取当前店元数据，薪资与成本显示人民币。

按[三端契约](../docs/development/接口.md#模块合同与平台查询)判断可用动作。未开放项标明限制，预览、示例和本地反馈不能作为提交成功的依据。

## 许可与版权

本目录中由青岛声浪传媒有限公司依法享有权利的原创代码、文档与设计属于闭源专有内容，适用仓库根目录的 [LICENSE](../LICENSE)。除适用法律或另行书面授权允许外，不授予使用、复制、修改、部署或分发许可。

第三方组件、字体、图标及其他素材仍适用各自原有许可证和版权声明，参见[第三方说明](../THIRD_PARTY_NOTICES.md)。

Copyright (c) 2026 青岛声浪传媒有限公司. All rights reserved.
