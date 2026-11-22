// 置空后，所有接口以相对路径（/api/v1/...）请求当前站点，
// 由前端 server.js 统一代理到后端；本地与校园网部署均自动适配，无需写死主机地址。
export const API_BASE_URL = ''
