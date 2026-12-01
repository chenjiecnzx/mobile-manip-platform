# App 与车端网关线（`app/`）

本目录用于存放手机原生 Android 控制端规划文档、基线接口盘点、通信协议设计，以及经老师确认授权纳入的清洗版 Android 工程源码。

## 1. 目录规划（关口 G1）

| 路径 | 阶段 | 职责与内容 | 归属状态 |
|---|---|---|---|
| `app/README.md` | A1~A2 | 本目录结构说明、仓库内外边界与 Android 原生构建基线 | 已建立 |
| `app/接口清单.md` | A1 | 基线 App（`0.3.5`）接口盘点、车端 ROS 2 映射（静态阅读，待实测）、断连分析与素材台账 | 已建立 |
| `app/协议v1设计.md` | A2 | App 与车端安全网关通信协议 v1、端口鉴权、超时限速与全链路故障矩阵（配套用例集位于 `core/evals/app_protocol_v1.jsonl`） | 本 PR 新增 |
| `app/android/` | A4 | 经老师拍板授权纳入的纯净原生 Android 工程（基于 `OrinAutonomousConsole` 的 20 个纯净 Java 类与 17 套原创 XML 矢量图标，登记至 `授权台账.md` 并在 PR 中附 G4 照搬核对结果，在 A4 完成协议 v1 替换与四项安全体验改造） | 规划中 |

> **车端网关与测试目录分层定案（详见 [协议v1设计.md](协议v1设计.md) 第 1.2 节）：** 不依赖 ROS 与具体车型的协议校验、鉴权、会话状态机、陈旧包拦截、看门狗重武装与限速纯逻辑进入 `core/mmp_core/`（接收外部注入的 `GatewayProfile`，单测位于 `core/tests/`）；ROSOrin Pro 车型参数及单端口 HTTP/WebSocket 服务与 ROS 2 节点接线进入 `adapters/rosorin/rosorin_app_gateway/`（单测位于 `adapters/rosorin/tests/`）。

## 2. 仓库内外边界与合规要求

1. **仓库外本地参考目录**：`0.3.5` 反编译还原验证工程与 `0.3.7` 离线对比源码留存于仓库外本地目录 `~/.local/share/mmp-platform/robot-remote-restored` 等处，不进入本公开仓库。
2. **禁止入库项**：安装包（APK）、下位机固件（`.hex` / `.bin`）、签名证书（`.jks` / `.keystore` / 口令）、编译中间产物（`build/`）、厂商原始图片及任何反编译产物均不进入本仓库（遵守 `AGENTS.md` 第 2 节第 1~3 条）。
3. **签名证书与配对密钥管理**：用于 APK 签名的证书及车端网关配对密钥（`~/.config/mmp-platform/gateway_key`）只私下保管，绝不写入仓库文件。
4. **A4 手机端底座定案**：经老师拍板同意，A4 阶段以获得作者授权的 `01-autonomous-mobile-apk/autonomous-apk-src`（仅含 20 个纯净自研 Java 类与 17 套原创 XML 矢量资产，与厂商原图零重叠）为底座纳入 `app/android/`，纳入前先登记 [授权台账.md](../授权台账.md)，在 A4 的 PR 中附上与 `wonderai-lab-decoded` 的 G4 照搬核对结果，并完成四项改造：① 删除连接/亮屏自动归中机械臂调用；② 补回按住期间 `150 ms` 周期发送；③ 合入 Android 10+ `bindProcessToNetwork` 车机热点绑定与诊断；④ 修通自主任务 `/enter` 后视频流重绑与取色确认闭环。

## 3. Android 原生构建基线

- **技术路线**：保持 Java 原生 Android 应用，零第三方网络/UI 依赖，不改为网页版。
- **本机验证工具链**：OpenJDK 17（Java 8 兼容编译）、`android-commandlinetools`（`15859902`）、`platforms;android-34`、`build-tools;34.0.0`、`platform-tools`（`37.0.3`）、`jadx`（`1.5.7`）。
- **历史基线参考**：`0.3.5`（`cn.orinlab.rosorin`）曾通过仓库外还原工程 `~/.local/share/mmp-platform/robot-remote-restored/build_apk.sh` 完成离线构建核验；A4 纳入 `app/android/` 后将提供仓库内一键干净克隆构建脚本（外部环境变量注入签名）。

## 4. A1~A5 任务路线

1. **A1**（依赖 A0，关口 G1、G4，已合并）：完成基线 App 还原盘点、全量接口与 ROS 2 节点映射、5 种断连场景分析、轻量照搬核对与 19 张图片台账，并更新 [操作方案.md](../操作方案.md)。
2. **A2**（依赖 A1，关口 G1、G3，当前阶段）：完成 [协议v1设计.md](协议v1设计.md) 与 [app_protocol_v1.jsonl](../core/evals/app_protocol_v1.jsonl)，规定单端口 `8765/tcp`、挑战应答鉴权、单控制权互斥、`0.50 s` 断连停车、车端限速及模块分层。
3. **A3**（依赖 A2；上车等 H1~H3，关口 G2、G3）：实现车端 App 网关（`core/mmp_core/app_gateway.py` 纯逻辑与 `adapters/rosorin/rosorin_app_gateway/` ROS 2 节点，初版接厂家驱动话题），保证 Python 3.10 兼容、所有运动通道超时及“停”指令无条件放行。
4. **A4**（依赖 A2；联调等 A3，关口 G2、G3、G4）：将获授权的纯净原生 Android 底座登记入库至 `app/android/`，改用协议 v1 并落实上述四项安全与体验修正，确保干净克隆可编译。
5. **A5**（依赖 A3、H6，关口 G2）：将车端网关后端由厂家驱动切换至自研适配器，并按 A3 用例复测架空断连停车。
