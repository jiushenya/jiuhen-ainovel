# novel-amplify 部署说明（草稿）

小说仿写工作台的云端版：Amplify Gen 2 托管静态前端 + CDK 自定义后端。
本文是部署操作草稿，命令与控制台路径以 AWS 当前界面为准。

## 架构一览

| 部分 | 实现 |
| --- | --- |
| 前端 | `public/index.html` 单页，Amplify Hosting 发布；运行时读取同目录 `amplify_outputs.json` |
| 登录 | Cognito 用户池（`defineAuth`，邮箱登录），前端直调 `USER_PASSWORD_AUTH` |
| API | API Gateway HTTP API，JWT authorizer 校验 Cognito IdToken；`ANY /api/{proxy+}` 与 `/api/health` 统一走 authorizer（未登录访问 health 返回 401 属预期） |
| 计算 | Python 3.12 Lambda ×2（代码资产 `amplify/functions/app`，handler 为 `api.handler` / `worker.handler`，900s / 1024MB） |
| 数据 | DynamoDB 单表（`pk`/`sk`，按需计费，`ttl` 过期）；S3 私有桶（`uploads/` 7 天清理）；KMS key 加密用户自带的模型 API Key |
| 成本护栏 | API 限流 10 req/s、突发 20；Lambda 预留并发 worker=2、api=5；DynamoDB 按需；日志保留 1 个月 |

Lambda 环境变量（两个函数相同）：`TABLE_NAME`、`BUCKET_NAME`、
`KMS_KEY_ID`、`WORKER_FUNCTION_NAME`。api 可 invoke worker，
worker 可自 invoke 续跑长任务；两者对表/桶/key 只有本项目资源的
读写与加解密权限。

注意：Lambda 代码资产按原样打包，**不会自动 `pip install`**。
`amplify/functions/app` 只应依赖 Python 标准库与运行时自带 boto3；
如需第三方包，把依赖 vendoring 进该目录一并提交。

## 前置条件

- AWS 账号（建议开启 MFA、设好账单告警，见下文）。
- GitHub 账号与一个仓库（私有即可）。
- 本地：Node.js ≥ 20、npm、Git。
- 模型 API Key（自备，费用另计，见「费用」一节）。

`package.json` 中的依赖版本为 2025 年的合理大版本
（`@aws-amplify/backend ^1.14`、`backend-cli ^1.8`、
`aws-cdk-lib ^2.189`、`constructs ^10.4`、`typescript ^5.9`）；
首次部署前建议 `npm install` 后以 npm 最新稳定版为准更新并提交
生成的 `package-lock.json`，之后可把 `amplify.yml` 的
`npm install` 改为 `npm ci`。

## 方式一：GitHub + Amplify 托管部署（推荐）

1. **推送代码到 GitHub**
   ```bash
   git init
   git add .
   git commit -m "novel-amplify"
   git branch -M main
   git remote add origin <你的仓库地址>
   git push -u origin main
   ```
   确认 `amplify_outputs.json`、`node_modules/` 未被提交（已在
   `.gitignore` 中）。

2. **Amplify 连接仓库**
   AWS 控制台 → Amplify → Create new app → GitHub → 授权并选择
   仓库与 `main` 分支。Amplify 会识别根目录 `amplify.yml`：
   backend 阶段执行
   `npx ampx pipeline-deploy --branch $AWS_BRANCH --app-id $AWS_APP_ID`
   部署后端并生成 `amplify_outputs.json`；frontend 阶段把
   `public/index.html` 复制为 `index.html`，与
   `amplify_outputs.json` 一起发布。

3. **确认服务角色**：首次创建时 Amplify 会要求/新建一个 IAM 服务
   角色用于后端部署（Gen 2 需要能部署 CloudFormation/CDK 资源），
   按向导默认创建即可，不要复用个人管理员密钥。

4. **等待部署**：首次后端部署通常需要数分钟到十几分钟。完成后
   在 Amplify 控制台拿到分支域名，形如
   `https://main.<app-id>.amplifyapp.com`。

5. **（建议）收紧 CORS**：首次部署前不知道域名，
   `amplify/backend.ts` 默认 `allowOrigins` 为 `https://*` 加本地源
   （HTTP API 不支持 `https://*.amplifyapp.com` 子域通配；接口另有
   JWT 把关）。拿到域名后，在 Amplify 控制台 → App settings →
   Environment variables 设置
   `ALLOWED_ORIGINS=https://main.<app-id>.amplifyapp.com`
   （多个源逗号分隔），重新部署即收紧为精确域名。

6. **注册首个用户**：打开站点，用自己的邮箱注册并输入邮件验证码
   确认，然后登录。确认能正常进入工作台、填入模型 API Key 并完成
   一次最小生成，再做下一步。

7. **（可选）关闭自助注册，只留自己**
   - 临时做法：Cognito 控制台 → 对应用户池 → Sign-up experience →
     关闭 self-service sign-up。**注意**：控制台改动与 CDK 模板不
     一致，下一次后端部署可能被改回开放注册，部署后需复查。
   - 长期做法：取消 `amplify/backend.ts` 中
     `allowAdminCreateUserOnly` 那段注释，提交并重新部署。此后
     新用户只能由管理员在 Cognito 控制台创建。

8. **后续更新**：推送到 `main` 即自动重新部署后端与前端。

## 设 Budgets 告警（强烈建议，部署当天就做）

AWS 控制台 → Billing and Cost Management → Budgets → Create budget：

- 类型选 Monthly cost budget，金额按能接受的上限设（例如
  5 或 10 美元）。
- 告警阈值至少设实际花费 80% 与 100% 两档，通知邮箱填常用邮箱。
- 可再加一个 forecasted（预测超支）告警，提前发现失控用量。

Budgets 只是告警、不会自动停机；真正的护栏是代码里的 API 限流
与 Lambda 预留并发。模型厂商侧也建议单独设消费上限/告警。

## 费用：免费额度对应与超额风险

个人低频使用时 AWS 侧大概率接近免费，但**不是零成本保证**，
额度与价格以 AWS 官网和所在区域为准，且部分免费额度只在新账号
前 12 个月有效：

| 服务 | 免费额度（约） | 超额后大致计费 |
| --- | --- | --- |
| Amplify Hosting | 构建分钟、存储、流量有月度免费量（新账号 12 个月） | 按构建分钟 / GB 存储 / GB 流量 |
| Lambda | 每月 100 万请求 + 40 万 GB-秒（长期免费） | 按请求数与 GB-秒；worker 长跑 900s×1GB 一次约 900 GB-秒，注意次数 |
| API Gateway HTTP API | 新账号 12 个月内每月约 100 万次 | 约 1 美元/百万次（区域不同） |
| DynamoDB 按需 | 存储与读写请求有月度免费量 | 按请求单位与 GB 存储；小说正文量级通常很小 |
| S3 | 新账号 12 个月 5GB 等 | 按 GB-月与请求；`uploads/` 已设 7 天清理 |
| Cognito | 每月活跃用户数在免费档内（个人使用远低于） | 按 MAU |
| **KMS key** | **无免费额度** | **约 1 美元/key/月** + 少量请求费，这是最确定的固定支出 |
| CloudWatch Logs | 每月 5GB 摄入等 | 已限保留 1 个月；日志别打印正文/API Key |

**模型 API 费用另计**，且通常是总成本的大头：Key 由用户自带、
经 KMS 加密存 DynamoDB，调用费直接记在模型厂商账号，与 AWS
账单无关。整本生成前先小批量试跑，确认单章成本再放量。

主要超额风险：worker 任务失控循环自 invoke（已有预留并发 2 与
API 限流兜底，但仍会持续产生 Lambda/模型费用）、开放注册被他人
滥用（见关闭自助注册）、日志或 S3 堆积。发现异常先在 Amplify
停用分支部署、在 Lambda 控制台把预留并发设为 0 止血，再排查。

## 没有 GitHub 时怎么办

- **Amplify 手动部署 zip 不支持 Gen 2 后端**：控制台的
  manual deploy 只发布静态文件，不会部署 `amplify/` 里的后端，
  也不会生成 `amplify_outputs.json`。把 zip 传上去最多得到一个
  没有登录/API 的空壳页。不要走这条路。
- **本地 sandbox 部署到自己账号**（无需 GitHub）：
  ```bash
  # 先配置 AWS 凭据（aws configure 或 SSO 登录），确认区域
  npm install
  npm run sandbox        # npx ampx sandbox
  ```
  sandbox 会在你的账号里部署一套个人后端并在根目录生成
  `amplify_outputs.json`，本地起静态服务器打开
  `public/index.html` 即可联调（CORS 已放行常见 localhost 端口）。
  用完 `npx ampx sandbox delete` 清理。sandbox 适合开发验证，
  不是长期托管：它绑定个人凭据与本机进程，正式使用仍建议
  GitHub + Amplify 分支部署。
- 也可以用其他 Git 托管（GitLab/Bitbucket/CodeCommit 等）
  连接 Amplify，流程与 GitHub 相同。

## 清理与删除

- 删除 Amplify 应用/分支会删除托管与大部分后端资源，但
  DynamoDB 表、S3 桶、KMS key 在代码中设为 `RETAIN` 防误删，
  需在各服务控制台手动删除（KMS key 删除有 7–30 天等待期，
  期间仍计费；S3 桶需先清空对象）。
- sandbox 环境用 `npx ampx sandbox delete`，同样注意上述保留资源。

## 故障排查

- **部署报预留并发相关错误**：新账号 Lambda 并发上限可能很低，
  设置 `reservedConcurrentExecutions`（worker=2、api=5）可能
  被拒。先在 Service Quotas 申请提高 Lambda 并发，或临时注释
  掉 `amplify/backend.ts` 中两处预留并发再部署（成本护栏随之
  失效，尽快补回）。
- **函数重名**：Lambda 显式命名为
  `novel-api-<app-id>-<branch>` / `novel-worker-<app-id>-<branch>`
  （sandbox 为 `novel-*-sandbox`）。同账号多沙箱并行时设
  `FUNCTION_NAME_SUFFIX` 环境变量区分。
- **登录报 auth flow 不支持**：确认后端已部署包含
  `ALLOW_USER_PASSWORD_AUTH` 的版本，且前端读的是最新
  `amplify_outputs.json`（强刷或清缓存）。
- **接口 401**：未登录或 IdToken 过期；`/api/health` 同样需要
  登录态，属设计如此。
- **接口 429**：触发 API 限流（10 req/s、突发 20），稍后重试
  或调大 `amplify/backend.ts` 中 `throttlingRateLimit/BurstLimit`。
- **前端拿不到配置**：检查构建日志中 frontend 阶段
  `ls -l index.html amplify_outputs.json` 是否都存在；
  outputs 缺失通常意味着 backend 阶段失败，先看 backend 日志。
- **长任务超过约 30 秒**：HTTP API 同步集成有约 30s 上限，
  长生成必须由 api 转交 worker 异步执行并轮询状态，不要在
  api 里同步等模型返回整本。
