/** CHG-DSH-005 页头余额组件测试（TC-DSH-005-023 / 024）。 */

import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { beforeEach, describe, expect, it, vi } from "vitest"
import { flushPromises, mount, type VueWrapper } from "@vue/test-utils"
import TwitterBalanceIndicator from "@/components/TwitterBalanceIndicator.vue"
import type { TwitterBalanceResponse } from "@/types/status"
import { statusApi } from "@/api/status"

vi.mock("@/api/status", () => ({
  statusApi: { getTwitterBalance: vi.fn() },
}))

const ElTooltipStub = {
  props: ["content"],
  template: '<div class="el-tooltip-stub" :data-content="content"><slot /></div>',
}

const ElIconStub = { template: "<span><slot /></span>" }

function makeBalance(
  overrides: Partial<TwitterBalanceResponse> = {},
): TwitterBalanceResponse {
  return {
    recharge_credits: 99999,
    fetched_at: "2026-12-22T02:00:00Z",
    source: "live",
    error: null,
    warning_threshold: 50000,
    danger_threshold: 10000,
    ...overrides,
  }
}

async function mountWith(balance: TwitterBalanceResponse): Promise<VueWrapper> {
  vi.mocked(statusApi.getTwitterBalance).mockResolvedValue(balance)
  const wrapper = mount(TwitterBalanceIndicator, {
    global: { stubs: { ElTooltip: ElTooltipStub, ElIcon: ElIconStub } },
  })
  await flushPromises()
  return wrapper
}

function tooltip(wrapper: VueWrapper): string {
  return wrapper.get(".el-tooltip-stub").attributes("data-content") ?? ""
}

describe("TwitterBalanceIndicator", () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it("test_balance_indicator_uses_api_units_and_new_link", async () => {
    const normal = await mountWith(makeBalance())
    expect(tooltip(normal)).toContain("TweetAPI 余额")
    expect(tooltip(normal)).toContain("API units")
    expect(tooltip(normal)).not.toContain("credits")
    expect(tooltip(normal)).not.toContain("TwitterAPI.io")
    expect(tooltip(normal)).toContain("刚刚获取")
    normal.unmount()

    const warning = await mountWith(
      makeBalance({ recharge_credits: 20000, source: "cache" }),
    )
    expect(tooltip(warning)).toContain("余额偏低")
    expect(tooltip(warning)).toContain("API units")
    expect(tooltip(warning)).toContain("缓存数据")
    warning.unmount()

    const danger = await mountWith(
      makeBalance({ recharge_credits: 5000, source: "stale" }),
    )
    const dangerText = tooltip(danger)
    expect(dangerText).toContain("API units")
    expect(dangerText).toContain("https://tweetapi.com/dashboard")
    expect(dangerText).not.toContain("TwitterAPI.io")
    expect(dangerText).not.toContain("credits")
    expect(dangerText).toContain("读取失败，显示上次成功结果")
    danger.unmount()

    const errorSource = await mountWith(makeBalance({ source: "error" }))
    expect(tooltip(errorSource)).toContain("查询失败")
    errorSource.unmount()

    const unknown = await mountWith(
      makeBalance({ recharge_credits: null, source: "error" }),
    )
    expect(unknown.text()).toContain("余额未知")
    expect(tooltip(unknown)).toContain("余额未知")
    unknown.unmount()
  })

  it("test_balance_indicator_error_path_has_no_old_thresholds", async () => {
    vi.mocked(statusApi.getTwitterBalance).mockRejectedValue(new Error("boom"))
    const wrapper = mount(TwitterBalanceIndicator, {
      global: { stubs: { ElTooltip: ElTooltipStub, ElIcon: ElIconStub } },
    })
    await flushPromises()

    expect(wrapper.text()).toContain("余额未知")

    const vueSource = readFileSync(
      resolve(process.cwd(), "src/components/TwitterBalanceIndicator.vue"),
      "utf-8",
    )
    expect(vueSource).not.toContain("warning_threshold: 50000")
    expect(vueSource).not.toContain("danger_threshold: 10000")
    expect(vueSource).toContain("warning_threshold: null")
    expect(vueSource).toContain("danger_threshold: null")

    const typeSource = readFileSync(
      resolve(process.cwd(), "src/types/status.ts"),
      "utf-8",
    )
    expect(typeSource).toContain("warning_threshold: number | null")
    expect(typeSource).toContain("danger_threshold: number | null")
    wrapper.unmount()
  })
})
