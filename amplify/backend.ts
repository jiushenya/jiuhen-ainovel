import { defineBackend } from '@aws-amplify/backend';
import { Duration, RemovalPolicy } from 'aws-cdk-lib';
import {
  CfnStage,
  CorsHttpMethod,
  HttpApi,
  HttpMethod,
} from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpJwtAuthorizer } from 'aws-cdk-lib/aws-apigatewayv2-authorizers';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnUserPoolClient } from 'aws-cdk-lib/aws-cognito';
import { AttributeType, BillingMode, Table } from 'aws-cdk-lib/aws-dynamodb';
import { Key } from 'aws-cdk-lib/aws-kms';
import { Code, Function as LambdaFunction, Runtime } from 'aws-cdk-lib/aws-lambda';
import { LogGroup, RetentionDays } from 'aws-cdk-lib/aws-logs';
import { BlockPublicAccess, Bucket, BucketEncryption } from 'aws-cdk-lib/aws-s3';

import { auth } from './auth/resource';

/**
 * novel-amplify 后端（Amplify Gen 2）
 *
 * defineAuth 负责 Cognito；其余资源（DynamoDB / S3 / KMS / Lambda /
 * HTTP API）没有对应的 define* 高层抽象，用 backend.createStack()
 * 拿一个自定义 CDK stack 直接建。
 *
 * 数据流：前端（Amplify Hosting 静态页）
 *   -> Cognito 邮箱登录拿 IdToken
 *   -> HTTP API（JWT authorizer 校验）-> api Lambda
 *   -> 异步任务 invoke worker Lambda（worker 可自 invoke 续跑长任务）
 *   -> DynamoDB 单表 / S3 私有桶 / KMS（加密用户自带模型 API Key）
 */

const backend = defineBackend({
  auth,
});

const stack = backend.createStack('NovelStack');

// ---------------------------------------------------------------------------
// Cognito app client：允许前端直调 InitiateAuth（USER_PASSWORD_AUTH）
// ---------------------------------------------------------------------------
// defineAuth 默认的 app client 流程以 SRP 为主；本项目前端是无构建的
// 静态页，直接用 USER_PASSWORD_AUTH + REFRESH_TOKEN_AUTH 更简单。
// 用 CDK escape hatch 改底层 CfnUserPoolClient，并保留 SRP 不破坏默认行为。
const userPool = backend.auth.resources.userPool;
const userPoolClient = backend.auth.resources.userPoolClient;
const cfnUserPoolClient = userPoolClient.node
  .defaultChild as CfnUserPoolClient;
cfnUserPoolClient.explicitAuthFlows = [
  'ALLOW_USER_SRP_AUTH',
  'ALLOW_USER_PASSWORD_AUTH',
  'ALLOW_REFRESH_TOKEN_AUTH',
];

// 注册完首个用户、只留自己用时，可把下面这段取消注释后重新部署，
// 永久关闭自助注册（只允许管理员建号）。在控制台手动关会被下一次
// CDK 部署按模板改回，所以要长期关闭请改代码，见 README-DEPLOY.md。
// const cfnUserPool = backend.auth.resources.cfnResources.cfnUserPool;
// cfnUserPool.adminCreateUserConfig = { allowAdminCreateUserOnly: true };

// ---------------------------------------------------------------------------
// DynamoDB 单表：pk / sk， 按需计费，ttl 属性做过期清理
// ---------------------------------------------------------------------------
const table = new Table(stack, 'NovelTable', {
  partitionKey: { name: 'pk', type: AttributeType.STRING },
  sortKey: { name: 'sk', type: AttributeType.STRING },
  // 按需计费：个人低频使用无预置容量成本，突发自动扩缩。
  billingMode: BillingMode.PAY_PER_REQUEST,
  timeToLiveAttribute: 'ttl',
  // 小说数据比省事重要：删 stack / 分支时保留表，避免误删；
  // 不再使用时在控制台手动删，见 README-DEPLOY.md 清理一节。
  removalPolicy: RemovalPolicy.RETAIN,
});

// 按用户列任务：api/worker 的 list_jobs 走此 GSI（owner + created_ts）
table.addGlobalSecondaryIndex({
  indexName: 'owner-index',
  partitionKey: { name: 'owner', type: AttributeType.STRING },
  sortKey: { name: 'created_ts', type: AttributeType.NUMBER },
});

// ---------------------------------------------------------------------------
// S3 私有桶：存导出文件 / 上传素材，uploads/ 前缀 7 天自动清理
// ---------------------------------------------------------------------------
const bucket = new Bucket(stack, 'NovelBucket', {
  blockPublicAccess: BlockPublicAccess.BLOCK_ALL,
  encryption: BucketEncryption.S3_MANAGED,
  enforceSSL: true,
  // 同上，保留桶防误删；桶内对象不会随 stack 删除自动清空。
  removalPolicy: RemovalPolicy.RETAIN,
  lifecycleRules: [
    {
      id: 'ExpireUploads',
      prefix: 'uploads/',
      expiration: Duration.days(7),
      abortIncompleteMultipartUploadAfter: Duration.days(7),
    },
  ],
});

// ---------------------------------------------------------------------------
// KMS key：加密用户自带的模型 API Key 后存 DynamoDB
// ---------------------------------------------------------------------------
// 注意 KMS key 本身约 1 美元/月，不在免费额度内，见 README-DEPLOY.md。
const kmsKey = new Key(stack, 'ApiKeyEncryptionKey', {
  description: 'novel-amplify: encrypt user-provided model API keys',
  enableKeyRotation: true,
  removalPolicy: RemovalPolicy.RETAIN,
});

// ---------------------------------------------------------------------------
// Lambda：api（同步接口）+ worker（长任务，可自 invoke 续跑）
// 代码资产同在 amplify/functions/app，handler 分别为 api.handler /
// worker.handler。资产按原样打包，不会自动 pip install requirements，
// 所以该目录只应依赖标准库 + 运行时自带 boto3，或把依赖 vendoring 进去。
// ---------------------------------------------------------------------------
// worker 需要知道自己的函数名才能自 invoke。若用自动生成的函数名再
// 通过环境变量引用自己，CloudFormation 会报循环依赖；因此显式命名，
// 并把同一个字符串同时用作函数名与 WORKER_FUNCTION_NAME。
// 后缀取 Amplify 构建注入的 AWS_APP_ID + AWS_BRANCH 区分分支；
// 本地 sandbox 没有这两个变量时退回 'sandbox'，同账号多人/多沙箱
// 并行时可用 FUNCTION_NAME_SUFFIX 环境变量手动区分，避免重名。
const functionNameSuffix = (
  process.env.FUNCTION_NAME_SUFFIX ??
  [process.env.AWS_APP_ID, process.env.AWS_BRANCH].filter(Boolean).join('-')
)
  .toLowerCase()
  .replace(/[^a-z0-9-]/g, '-')
  .replace(/^-+|-+$/g, '');
const suffix = functionNameSuffix || 'sandbox';
// Lambda 函数名上限 64 字符，截断后去掉末尾连字符。
const workerFunctionName = `novel-worker-${suffix}`
  .slice(0, 64)
  .replace(/-+$/, '');
const apiFunctionName = `novel-api-${suffix}`.slice(0, 64).replace(/-+$/, '');

const sharedEnvironment = {
  TABLE_NAME: table.tableName,
  BUCKET_NAME: bucket.bucketName,
  KMS_KEY_ID: kmsKey.keyId,
  WORKER_FUNCTION_NAME: workerFunctionName,
};

function makeLogGroup(id: string, functionName: string): LogGroup {
  // 显式建日志组并限 1 个月保留，避免 CloudWatch Logs 无限堆积计费。
  return new LogGroup(stack, id, {
    logGroupName: `/aws/lambda/${functionName}`,
    retention: RetentionDays.ONE_MONTH,
    removalPolicy: RemovalPolicy.DESTROY,
  });
}

const workerFn = new LambdaFunction(stack, 'WorkerFunction', {
  functionName: workerFunctionName,
  runtime: Runtime.PYTHON_3_12,
  code: Code.fromAsset('amplify/functions/app'),
  handler: 'worker.handler',
  // 长任务（整本生成等）靠单次 900s + 自 invoke 分段续跑。
  timeout: Duration.seconds(900),
  memorySize: 1024,
  // 成本护栏：限制并发，防失控循环烧钱；不够用时调大。
  // 注意：若账号 Lambda 并发上限很低，设置预留并发可能部署失败，
  // 处理办法见 README-DEPLOY.md 故障排查。
  reservedConcurrentExecutions: 2,
  environment: sharedEnvironment,
  logGroup: makeLogGroup('WorkerLogGroup', workerFunctionName),
});

const apiFn = new LambdaFunction(stack, 'ApiFunction', {
  functionName: apiFunctionName,
  runtime: Runtime.PYTHON_3_12,
  code: Code.fromAsset('amplify/functions/app'),
  handler: 'api.handler',
  // 与 worker 统一 900s；但经 HTTP API 同步调用时实际受 API Gateway
  // 约 30s 集成超时上限约束，长活必须转交 worker 异步执行。
  timeout: Duration.seconds(900),
  memorySize: 1024,
  reservedConcurrentExecutions: 5,
  environment: sharedEnvironment,
  logGroup: makeLogGroup('ApiLogGroup', apiFunctionName),
});

// 最小化权限：只给本项目的表 / 桶 / key，不给通配资源。
for (const fn of [apiFn, workerFn]) {
  table.grantReadWriteData(fn);
  bucket.grantReadWrite(fn);
  kmsKey.grantEncryptDecrypt(fn);
}
// api 触发 worker；worker 自 invoke 续跑。
workerFn.grantInvoke(apiFn);
workerFn.grantInvoke(workerFn);

// ---------------------------------------------------------------------------
// API Gateway HTTP API：JWT authorizer（Cognito）+ CORS + 限流
// ---------------------------------------------------------------------------
// CORS：HTTP API 的 allowOrigins 不支持 https://*.amplifyapp.com 这类
// 子域通配，只支持精确 origin 或 https://* 这类前缀通配。首次部署前
// 还不知道 Amplify 分配的域名，所以默认放行 https://* 与本地开发源；
// 部署后建议在 Amplify 环境变量里设 ALLOWED_ORIGINS 为精确域名
// （逗号分隔，如 https://main.<app-id>.amplifyapp.com）再重新部署收紧。
// 接口本身有 JWT authorizer 把关，CORS 放宽不等于免登录。
const allowedOrigins = process.env.ALLOWED_ORIGINS
  ? process.env.ALLOWED_ORIGINS.split(',')
      .map((origin) => origin.trim())
      .filter(Boolean)
  : [
      'https://*',
      'http://localhost:3000',
      'http://localhost:5173',
      'http://localhost:8000',
      'http://127.0.0.1:8000',
    ];

const jwtAuthorizer = new HttpJwtAuthorizer(
  'CognitoJwtAuthorizer',
  `https://cognito-idp.${stack.region}.amazonaws.com/${userPool.userPoolId}`,
  {
    jwtAudience: [userPoolClient.userPoolClientId],
  },
);

const httpApi = new HttpApi(stack, 'NovelHttpApi', {
  apiName: 'novel-amplify-api',
  corsPreflight: {
    allowOrigins: allowedOrigins,
    allowMethods: [CorsHttpMethod.ANY],
    allowHeaders: ['authorization', 'content-type'],
    maxAge: Duration.hours(1),
  },
  // 统一走 authorizer，包括 /api/health：前端登录后才做健康检查，
  // 省一条公开路由，也避免未授权探测。未带 token 访问返回 401 属预期。
  defaultAuthorizer: jwtAuthorizer,
});

httpApi.addRoutes({
  path: '/api/{proxy+}',
  methods: [HttpMethod.ANY],
  integration: new HttpLambdaIntegration('ApiProxyIntegration', apiFn),
  authorizer: jwtAuthorizer,
});

// 与 {proxy+} 并存：HTTP API 按最具体路由匹配，/api/health 命中此条。
httpApi.addRoutes({
  path: '/api/health',
  methods: [HttpMethod.ANY],
  integration: new HttpLambdaIntegration('ApiHealthIntegration', apiFn),
  authorizer: jwtAuthorizer,
});

// 成本护栏：默认阶段限流 10 req/s、突发 20。个人使用足够；
// 被限流返回 429，不够用时调大。
const cfnStage = httpApi.defaultStage?.node.defaultChild as
  | CfnStage
  | undefined;
if (cfnStage) {
  cfnStage.defaultRouteSettings = {
    throttlingRateLimit: 10,
    throttlingBurstLimit: 20,
  };
}

// ---------------------------------------------------------------------------
// 输出：auth 段由 defineAuth 自动进 amplify_outputs.json；
// 这里只补前端需要的 API 地址与 region（custom 段）。
// ---------------------------------------------------------------------------
backend.addOutput({
  custom: {
    apiUrl: httpApi.apiEndpoint,
    region: stack.region,
  },
});
