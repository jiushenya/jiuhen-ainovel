# novel-helper 云端版（AWS Amplify Gen 2）

参考小说拆书仿写工作台的云端版：前端静态页托管在 Amplify Hosting，后端无服务器，
关掉网页后云端继续逐章写完全本再停止。部署步骤见 [README-DEPLOY.md](README-DEPLOY.md)。

## 架构

```
浏览器（public/index.html，简单版 UI）
  │  Cognito 邮箱登录 → IdToken
  ▼
API Gateway HTTP API（JWT authorizer + 限流 10/s）
  ▼
api Lambda（Python 3.12）──异步 invoke──▶ worker Lambda（自续链）
  │                                        每步：抓取拆章 / 地图一批 /
  │                                        指纹 / 总纲 / 一章，完成后
  │                                        invoke 自己下一步，写满停止
  ├─ DynamoDB 单表：任务状态（pk=JOB#<id>，GSI owner-index 按用户列任务）
  ├─ S3 私有桶：作品文件 projects/<user>/<project>/AI_Edit/...、上传暂存 uploads/（7 天清理）
  └─ KMS：加密用户自带模型 API Key
模型调用：用户在页面设置服务商/Base URL/模型/API Key，后端代理调用 OpenAI 兼容接口
```

确认点：取消「自动确认」时任务停在 `awaiting`（指纹/总纲各一次），前端点确认后继续续链。

## 新增功能（相对本地版）

- **自定义模型服务商**：设置区预设 DeepSeek / OpenAI / Moonshot / 通义千问 / 自定义，
  Base URL、模型名、API Key（显示/隐藏、清除）、测试连接（后端代理，避免 CORS）。
- **全局 Prompt**：对所有生成阶段生效，注入每一次模型调用的 system 提示。
- **登录保护**：Cognito 邮箱注册/登录，所有 API 需 JWT；作品按用户隔离。
- 来源：网址抓取（同本地版）、文件上传（txt/md ≤20MB，S3 预签名）、粘贴文本。

## 安全设计（API Key）

- Key 只存浏览器 localStorage，随创建任务请求发给后端；
- 后端用 KMS 加密后把密文存在任务记录里（续链需要），明文不落盘、不进日志、
  不进公开任务视图，错误信息会脱敏；
- 任务完成/失败后立即删除密文；「继续写下一章」需前端重新带上 Key；
- 抓取 Cookie 同样加密保存、任务结束删除；
- Base URL 强制 https 并拦截内网地址；抓取 URL 拦截本机/内网（SSRF 防护）；
- 取舍说明：任务进行期间密文在 DynamoDB 中，AWS 账号被攻破时攻击者可调用 KMS 解密，
  因此请给 AWS 账号开 MFA、部署后关闭自助注册（见部署说明）。

## 与本地版的差异

- 不支持 docx（上传与直链都不行，请转 txt）；不支持本地文件路径/已拆文件夹，
  改为上传或粘贴；
- URL 正文 XPath 只支持 `//tag`、`//*[@id="x"]`、`//tag[@class="x"]` 简单形式
  （云端无 lxml，用标准库解析）；
- 任务文档区只展示指纹、总纲与最近 3 章（全部文件在已生成项目里查看/下载）；
- 上限：新作 ≤300 章、参考 ≤800 章、同时进行中任务 ≤2、每日任务 ≤20（成本护栏）；
- DSH 指令/终端命令面板已移除（云端不需要）。

## 成本

Amplify Basic 免费额度覆盖前端托管与构建；后端 Lambda/DynamoDB/S3/API Gateway/
Cognito 都有各自免费额度，个人低频使用基本在额度内。例外：KMS key 约 $1/月
不在免费内；worker 长跑按 GB-秒计费，整本生成可能超出 Lambda 免费额度产生小额费用；
**模型 API 费用另计**（走你自己的服务商账号，通常是大头）。部署后请设 AWS Budgets
告警，细节见 README-DEPLOY.md。

## 本地验证

```bash
python3 tests/test_local.py   # 假模型跑通状态机：全流程/确认点/指纹/项目/校验
```

## 目录

```
public/index.html            前端（简单版 + 登录 + 模型/全局 Prompt 设置）
amplify/backend.ts           Gen2 后端：Auth + 自定义 CDK 资源
amplify/auth/resource.ts     Cognito 邮箱登录
amplify/functions/app/       Python Lambda 代码（api/worker/core/prompts/fetch_url/split_text）
amplify/functions/app/guides/ 写作指南（移植自本地版，后端提示词读取）
amplify.yml                  Amplify 构建配置
tests/test_local.py          本地 mock 测试
README-DEPLOY.md             部署步骤与成本/清理说明
```
