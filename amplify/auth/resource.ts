import { defineAuth } from '@aws-amplify/backend';

/**
 * Cognito 邮箱登录。
 *
 * - loginWith.email: 以邮箱为用户名，注册时发送邮箱验证码确认。
 * - 未开启 MFA / 社交登录 / 手机号登录，保持单用户自用场景的最小面。
 * - defineAuth 会自动把 userPoolId / userPoolClientId / region 等
 *   写入 amplify_outputs.json 的 auth 段，前端据此直调 Cognito。
 * - app client 的 USER_PASSWORD_AUTH 流程在 amplify/backend.ts 里
 *   用 CDK escape hatch 补上（defineAuth 默认只开 SRP 等流程）。
 */
export const auth = defineAuth({
  loginWith: {
    email: true,
  },
});
