# Project Rules

## 项目说明
这是一个基于 FastAPI 项目，目标是实现一个基于 LLM 的因子挖掘系统。


## 功能规划

> 功能规划用于帮助在设计和开发具体功能时进行全面考虑，方便后续功能的开发与扩展

- 用户系统：支持手机号 + OTP、邮箱 + 密码登录/注册
- 因子库 & 回测记录：
  - 因子库：与用户绑定的因子列表
  - 回测记录：与因子对应的回测记录，记录因子回测的 IC、ICIR、收益曲线等数据
- 基于 LLM 的因子挖掘
  - 使用 langchain 实现 Agent
  - 实现基于 Qlib 的 Backtest Tool，用于回测 AI 生成的因子表达式
  - Chat History 使用 `PostgresSaver` 保存到 postgres 数据库中
  - AI 生成的因子表达式和回测结果自动记录到 `因子库` & `回测记录` 中
- 其他业务功能：
  - 查询 Chats 列表、查询指定 Chat 的对话记录
  - 初期系统免费使用，后期加入充值（Credits、订阅）系统


## 注意事项
- 仅考虑 `backend` 的实现，`frontend` 不在该项目中
- 增加或修改 Entity 后，记得使用 alembic 生成数据库迁移文件
- 执行命令前，执行 `source .venv/bin/activate` 以激活虚拟环境
