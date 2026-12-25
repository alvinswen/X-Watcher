/** 系统状态概览相关类型定义。 */

/** 推文统计 */
export interface TweetsStatus {
  total: number
  latest_tweet_at: string | null
  today_count: number
}

/** 关注统计 */
export interface FollowsStatus {
  total: number
  active: number
  inactive: number
}

/** 摘要统计 */
export interface SummariesStatus {
  total: number
  pending_tweets: number
}

/** 系统信息 */
export interface SystemStatus {
  server_start_time: string | null
  database_size_mb: number | null
}

/** 状态概览响应 */
export interface StatusOverviewResponse {
  tweets: TweetsStatus
  follows: FollowsStatus
  summaries: SummariesStatus
  system: SystemStatus
}

/** 服务连通性验证项 */
export interface ServiceValidation {
  status: "healthy" | "unhealthy"
  latency_ms?: number
  error?: string
}

/** 配置验证响应 */
export interface ConfigValidateResponse {
  twitter_api: ServiceValidation
  database: ServiceValidation
}

/** TweetAPI 余额响应（字段名兼容旧契约，Q-03 未裁前不改名） */
export interface TwitterBalanceResponse {
  recharge_credits: number | null
  fetched_at: string | null
  source: "live" | "cache" | "stale" | "error"
  error: string | null
  warning_threshold: number | null
  danger_threshold: number | null
}
