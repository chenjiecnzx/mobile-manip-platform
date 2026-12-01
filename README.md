# Orin 移动操作主控平台

自建的主控软件栈：跑在 NVIDIA Jetson 上，控制底盘和机械臂，接雷达和相机，能用本地大模型把一句话变成动作。当前驱动的硬件是幻尔 ROSOrin Pro（Orin NX 16GB），以后换硬件只换适配器。

## 先读什么

1. [操作方案](操作方案.md)：每一步谁做、怎么做、怎么算过关。参与项目先读这份。
2. [技术路线](技术路线.md)：为什么这样设计。
3. [接口台账](adapters/rosorin/接口台账.md)：厂商出厂系统的接口。
4. [智能体协作规则](AGENTS.md)：写代码、开 PR、关口审查的规矩，人和智能体都照它做。
5. [项目进度](进度.md) 与 [授权台账](授权台账.md)：当前进展、第三方依赖与素材登记。

## 目录

```
core/                    平台核心：纯 Python，不依赖 ROS 和具体硬件
  mmp_core/intents.py      意图校验器
  mmp_core/timeout.py      运动指令单调时钟超时器
  mmp_core/app_gateway.py  车端 App 安全网关状态机与协议 v1 校验器
  evals/intents_zh.jsonl   大模型评测集
  evals/app_protocol_v1.jsonl  App 协议 v1 回归测试用例集
adapters/rosorin/        练手车的适配，只留在实验室
  rrc_protocol/codec.py    控制板串口协议的编解码
  rosorin_driver/          麦轮逆解、底盘指令超时、控制板会话
  接口台账.md
app/                     手机控制端目录规划、接口盘点与通信协议规范
  README.md                目录规划、仓库内外边界与 A4 原生底座定案
  接口清单.md              基线 App 接口盘点、断连分析与素材替换台账
  协议v1设计.md            App 与车端安全网关通信协议 v1 设计说明
tools/                   仓库合规检查与开发辅助脚本
  check_repo.py            提交前与 CI 合规护栏检查器
```

包名前缀 `mmp` 是 mobile manipulation platform 的缩写。

厂家资料文件夹 `ROSOrin Pro智能小车(Orin NX)/` 也在本目录下，但已被 `.gitignore` 排除，不进仓库。

## 克隆后初始化与跑测试

每次新克隆仓库后，先在仓库根目录执行一次以启用提交前护栏钩子：

```bash
git config core.hooksPath .githooks
```

在仓库根目录执行检查与测试，需要 Python 3.10 以上，不需要安装任何第三方包：

```bash
python3 tools/check_repo.py --all
python3 -m unittest discover -s core -t core
python3 -m unittest discover -s adapters/rosorin -t adapters/rosorin
python3 -m unittest discover -s tools -t tools
```

## 三条规矩

1. 厂商代码不进仓库，密钥不进仓库。
2. 每次提交带测试；实测结果留记录。
3. 会让车或臂动的程序由人启动，车旁要有人。

完整的规矩见操作方案第 2 节。
