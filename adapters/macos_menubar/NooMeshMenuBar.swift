import AppKit
import Combine
import CoreImage.CIFilterBuiltins
import Darwin
import Foundation
import SwiftUI
import UniformTypeIdentifiers

// MARK: - Snapshot Models

struct FeishuStatus: Decodable, Equatable {
    let configured, enabled, paired, sdk_available: Bool
    let awaiting_owner: Bool?
    let status: String
    let app_id, paired_user, session_id, last_error: String?
    let approval_mode: String?

    var connected: Bool { enabled && status == "connected" }
    var autoReviewEnabled: Bool { approval_mode == "auto_review" }
    var label: String {
        if status == "error" { return configured ? "连接异常" : "配置异常" }
        if !configured { return "未配置" }
        if !enabled { return "已暂停" }
        if !connected { return "连接中" }
        if awaiting_owner == true { return "待发首条消息" }
        return paired ? "已连接" : "待配对"
    }
    var dotColor: Color {
        if status == "error" { return .orange }
        if !enabled { return GlassPalette.standbyDot }
        return connected && paired ? GlassPalette.onlineDot : .orange
    }
}

private struct FeishuPairing: Decodable {
    let code: String
    let expires_at: TimeInterval
}

private struct FeishuConnectEvent: Decodable {
    enum Status: String, Decodable { case preparing, installing, waiting, connected, error }
    let status: Status
    let message, url: String?
    let expires_at: TimeInterval?

    func qrImage() -> CGImage? {
        guard let url = url, let parts = URLComponents(string: url), parts.scheme == "https",
              parts.host == "open.feishu.cn" || parts.host == "accounts.feishu.cn",
              parts.user == nil, parts.password == nil, parts.port == nil else { return nil }
        let generator = CIFilter.qrCodeGenerator()
        generator.message = Data(url.utf8)
        generator.correctionLevel = "M"
        guard let code = generator.outputImage else { return nil }
        // Keep one pixel per module and at least four white modules on every side.
        let bounds = code.extent.insetBy(dx: -4, dy: -4)
        let padded = code.composited(over: CIImage(color: .white).cropped(to: bounds))
        return CIContext().createCGImage(padded, from: bounds)
    }
}

private enum FeishuScan {
    case idle, preparing, installing, waiting(CGImage, Date), connected(String), failed(String)
}

struct HostStatusSnapshot: Decodable, Equatable {
    let online: Bool
    let pid: Int?
    let auto_dream: Bool
    let dream_interval_seconds: Int?
    let last_dream_at: String?
    let last_dream_ago: String?
    let authorized_workspaces: [String]?
    let feishu: FeishuStatus?
    let teams_away_only: Bool
    let teams_inbox: Bool
    let teams_relay: Bool?
    let teams_notify: Bool?
    let teams_inbox_configured: Bool?
    let teams_relay_configured: Bool?
    let teams_notify_configured: Bool?
    let teams_configured: Bool?
    let teams_connected: Bool?
    let teams_paused_private_ip: Bool?
    let teams_allow_private_network: Bool?
    let teams_has_public_ip: Bool?
    let teams_local_ip: String?
    let teams_pause_reason: String?
    let teams_away_idle_seconds: Int?
    let teams_poll_seconds: Int?

    var isTeamsPausedPrivateIP: Bool {
        teams_paused_private_ip ?? false
    }

    var isTeamsConnected: Bool {
        if isTeamsPausedPrivateIP { return false }
        return teams_connected ?? (teams_away_only || teams_inbox || (teams_relay ?? false) || (teams_notify ?? false))
    }

    var isTeamsConfigured: Bool {
        teams_configured ?? (isTeamsConnected || isTeamsPausedPrivateIP)
    }

    var isRelayEnabled: Bool {
        if isTeamsPausedPrivateIP { return false }
        return teams_relay ?? teams_away_only
    }

    var isRelayConfigured: Bool {
        teams_relay_configured ?? isRelayEnabled
    }

    var isInboxConfigured: Bool {
        teams_inbox_configured ?? teams_inbox
    }

    var isNotifyEnabled: Bool {
        if isTeamsPausedPrivateIP { return false }
        return teams_notify ?? false
    }

    var isNotifyConfigured: Bool {
        teams_notify_configured ?? isNotifyEnabled
    }

    var isTeamsAllowPrivateNetwork: Bool {
        teams_allow_private_network ?? false
    }

    var hasPublicIP: Bool {
        teams_has_public_ip ?? true
    }

    var teamsPillLabel: String {
        if isTeamsPausedPrivateIP {
            return "Teams 已暂停"
        }
        return isTeamsConnected ? "Teams 远程接力" : "Teams 未打通"
    }

    var teamsPillHelp: String {
        if isTeamsPausedPrivateIP {
            let ipPart = teams_local_ip.map { "（内网 IP \($0)）" } ?? ""
            return "本机处于路由器内网无公网 IP\(ipPart)，已自动关闭 Teams 消息功能 · 点击查看原因或临时开启"
        }
        return isTeamsConnected
            ? "Teams 远程接力已打通 · 点击查看通道状态或内网自动保护设置"
            : "本机尚未打通 Teams 远程接力 · 点击查看如何打通"
    }
}

struct TotalsSnapshot: Decodable, Equatable {
    let today_hits: Int
    let total_hits: Int
    let memos: Int
    let claims: Int
    let solutions: Int
    let themes: Int
    let workspaces: Int?
    let open_sessions: Int
    let active_sessions: Int
}

struct WorkspaceSummaryItem: Decodable, Identifiable, Equatable {
    let id: String
    let root: String
    let platform: String
    let stack_label: String?
    let auto_discovered: Bool?
    let exists: Bool
    let authorized: Bool
    let is_primary: Bool
    let memos: Int
    let claims: Int
    let solutions: Int
    let total_knowledge: Int
    let open_sessions: Int
    let dpo_active: Int?
    let dpo_stale: Int?
    let dpo_self_rework: Int?
    let pending_rulepack_candidates: Int?
    let pr_collector_enabled: Bool?
    let pr_collector_provider: String?
    let open_watched_prs: Int?
    let atlas_auto_learn_enabled: Bool?
}

struct PendingRulepackCandidateItem: Decodable, Identifiable, Equatable {
    var id: String { "\(workspace):\(candidate_id)" }
    let workspace: String
    let candidate_id: String
    let category: String
    let cluster_key: String
    let support_pr_count: Int
    let precision_score: Double
    let title: String
    let rule_kind: String?
    let rule_pattern: String?
    let layer_paths: [String]?
    let spec_sha256: String
}

struct WatchedPrItem: Decodable, Identifiable, Equatable {
    var id: String { "\(workspace):\(repository):\(pr_number)" }
    let workspace: String
    let repository: String
    let pr_number: Int
    let distilled_count: Int
    let updated_ago: String
}

struct RecentPairPreviewItem: Decodable, Identifiable, Equatable {
    var id: String { "\(workspace):\(pair_id)" }
    let workspace: String
    let pair_id: String
    let source_review_id: String
    let module_key: String
    let category_label: String
    let origin: String
    let summary: String
    let has_code_contrast: Bool
    let created_ago: String
}

struct WorkspaceEvolutionItem: Decodable, Identifiable, Equatable {
    var id: String { workspace }
    let workspace: String
    let atlas_synced: Bool
    let atlas_slots_total: Int
    let atlas_completeness_pct: Double
    let principles_count: Int
    let runtime_principles_count: Int
    let consolidated_fragments_count: Int
    let convergence_score: Double?
    let seam_hit_pct: Double?
    let rejected_catch_pct: Double?
    let merged_clean_pct: Double?
    let active_pairs: Int
    let last_evolved_ago: String
}

struct AutonomousLearningSnapshot: Decodable, Equatable {
    let dpo_active_total: Int
    let dpo_stale_total: Int
    let dpo_self_rework_total: Int
    let pending_candidates_total: Int
    let pending_candidates: [PendingRulepackCandidateItem]
    let open_watched_prs_total: Int
    let watched_prs: [WatchedPrItem]
    let retrospected_prs_7d: Int
    let total_rework_7d: Int
    let avg_rework_per_pr_7d: Double
    let repeat_category_hits_7d: Int
    let enabled_collectors_count: Int
    let indexed_files_total: Int?
    let module_priors_total: Int?
    let atlas_slots_total: Int?
    let atlas_slots_filled: Int?
    let atlas_slots_drifted: Int?
    let auto_learn_enabled: Bool?
    let auto_learn_enabled_count: Int?
    let auto_learn_total_workspaces: Int?
    let recent_pairs_24h: Int?
    let recent_pairs_preview: [RecentPairPreviewItem]?
    let principles_total: Int?
    let runtime_principles_total: Int?
    let consolidated_fragments_total: Int?
    let workspace_evolutions: [WorkspaceEvolutionItem]?
}

struct GasGaugeSnapshot: Decodable, Equatable {
    let total_saved_tokens: Int
    let total_saved_formatted: String
    let today_saved_tokens: Int
    let today_saved_formatted: String
    let total_injected_tokens: Int
    let today_injected_tokens: Int
    let reused_acquisition_tokens: Int
    let reused_acquisition_formatted: String
    let roi_multiple: Double
    let fill_ratio: Double
    let next_milestone_tokens: Int
    let next_milestone_formatted: String
}

struct TimeGaugeSnapshot: Decodable, Equatable {
    let compared: Int
    let unknown: Int
    let total_net_ms: Int
    let total_net_formatted: String
    let today_net_ms: Int
    let today_net_formatted: String
    let total_baseline_ms: Int
    let total_baseline_formatted: String
    let total_active_ms: Int
    let total_active_formatted: String
    let speedup_multiple: Double
    let fill_ratio: Double
    let next_milestone_ms: Int
    let next_milestone_formatted: String
    let timed_net_ms: Int?
    let estimated_net_ms: Int?
}

struct SessionKnowledgeItem: Decodable, Identifiable, Equatable {
    var id: String { "\(workspace ?? ""):\(kind):\(subject)" }
    let kind: String
    let subject: String
    let workspace: String?
    let title: String
    let event: String
    let time_ago: String
    let saved_tokens: Int?
    let saved_formatted: String?
    let acquisition_tokens: Int?
    let acquisition_formatted: String?
    let source: String?
}

struct LiveSessionItem: Decodable, Identifiable, Equatable {
    var id: String { session }
    let session: String
    let session_short: String
    let client: String
    let workspace: String
    let display_workspace: String?
    let association_detail: String?
    let title: String
    let state: String
    let last_query: String
    let knowledge_used: [SessionKnowledgeItem]
    let saved_tokens: Int?
    let saved_formatted: String?
    let updated_ago: String
}

struct ActivityFeedItem: Decodable, Identifiable, Equatable {
    let id: String
    let event_type: String
    let kind: String
    let badge: String
    let action: String
    let title: String
    let subject: String
    let workspace: String
    let session_short: String
    let task_title: String
    let occurred_at: String
    let time_ago: String
    let saved_tokens: Int?
    let acquisition_tokens: Int?
    let token_badge: String?
}

struct FrequentKnowledgeItem: Decodable, Identifiable, Equatable {
    let kind: KnowledgeCategory
    let workspace, subject, title: String
    let sessions_count: Int
    var id: [String] { [kind.rawValue, workspace, subject] }
}

struct LearningToday: Decodable, Equatable {
    let workspace, headline, date: String
    let pending: Int?
    let revision: String?
    let count: Int
}

struct LearningHome: Decodable {
    struct DreamStatus: Decodable {
        let detail, next_step, host: String
        let authorized, local_hints: Bool
    }
    let dream_status: DreamStatus?
    struct Lesson: Decodable, Identifiable {
        let kind, subject, title, category, why, takeaway, basis, question: String
        let needs_correction: Bool?
        var id: [String] { [kind, subject] }
        var attribution: String {
            if needs_correction == true { return "待纠正 · 已暂停复用" }
            if basis == "inferred" { return "推断，待验证" }
            if kind == "claim" { return "当时的实测记录" }
            return basis == "observed" ? "作者观察" : "历史经验"
        }
    }
    struct Insight: Decodable {
        let title, why, principle, try_next, question: String
        let sources: [Int]
    }
    struct ReviewAction: Decodable, Equatable {
        let label, action: String
        let value: String?
        let input: Bool
    }
    struct ReviewCard: Decodable, Equatable {
        let kind, id, title, body: String
        let version: Int
        let actions: [ReviewAction]
        var rowID: [String] { [kind, id, String(version)] }
    }
    struct Receipt: Decodable { let status, message: String }
    struct RepoPillars: Decodable {
        let indexed_files, modules_count, priors_count, norms_count, recent_priors_count: Int
        let active_memos_count, verified_claims_count, verified_solutions_count: Int
        let active_pairs_total, recent_pairs_count, recent_prs_count, self_rework_total: Int
        let pending_gates_count, active_rulepacks_count: Int
    }
    struct RepoContrastPair: Decodable, Identifiable {
        var id: String { pair_id }
        let pair_id, source_review_id, module_key, path, symbol: String
        let line: Int?
        let category, category_label, origin, created_at, completed_at: String
        let summary, critique, author_reply, rejected_snippet, chosen_snippet: String
        let has_code_contrast: Bool
    }
    struct RepoPriorUpdate: Decodable, Identifiable {
        var id: String { module_key }
        let module_key, layer, updated_at: String
        let file_count, symbol_count, norms_count, style_pairs_count: Int
    }
    struct RepoAtlasSlot: Decodable, Identifiable {
        var id: String { slot_id }
        let slot_id, title, question, maturity, maturity_label, repo_delta_preview: String
        let confidence: Double
        let has_explored_delta: Bool
    }
    struct RepoAtlasAutoLearn: Decodable {
        let enabled: Bool
        let mode, backend, last_run_at: String
        let slots_per_dream: Int
    }
    struct RepoAtlasOverview: Decodable {
        let archetype: String
        let synced: Bool
        let total_slots: Int
        let completeness_pct: Double
        let slots: [RepoAtlasSlot]
        let auto_learn: RepoAtlasAutoLearn?
    }
    struct RepoLearning: Decodable {
        let pillars: RepoPillars
        let atlas: RepoAtlasOverview?
        let recent_pairs: [RepoContrastPair]
        let recent_priors: [RepoPriorUpdate]
    }
    let review_cards: [ReviewCard]?
    let highlights: [Int]?
    let weekly_changes: [String]?
    let repo_learning: RepoLearning?
    let workspace, headline, date: String
    let days, count: Int
    let mode: String?
    let items: [Lesson]
    let insights: [Insight]
}

struct MenuBarSnapshot: Decodable, Equatable {
    let learning_today: LearningToday?
    let schema: String
    let updated_at: String
    let machine_name: String
    let primary_workspace: String?
    let just_hit_knowledge: Bool
    let last_hit_ago: String
    let host: HostStatusSnapshot
    let totals: TotalsSnapshot
    let workspaces: [WorkspaceSummaryItem]?
    let autonomous_learning: AutonomousLearningSnapshot?
    let gas_gauge: GasGaugeSnapshot
    let time_gauge: TimeGaugeSnapshot?
    let investigation_time: InvestigationSummary?
    let frequent_knowledge: [FrequentKnowledgeItem]
    var live_sessions: [LiveSessionItem]
    let recent_activity: [ActivityFeedItem]

    var resolvedWorkspaces: [WorkspaceSummaryItem] {
        if let workspaces = workspaces {
            return workspaces
        }
        return (host.authorized_workspaces ?? []).map { wsId in
            WorkspaceSummaryItem(
                id: wsId,
                root: "",
                platform: wsId.components(separatedBy: "/").last ?? "generic",
                stack_label: nil,
                auto_discovered: nil,
                exists: true,
                authorized: true,
                is_primary: wsId == primary_workspace,
                memos: 0,
                claims: 0,
                solutions: 0,
                total_knowledge: 0,
                open_sessions: 0,
                dpo_active: nil,
                dpo_stale: nil,
                dpo_self_rework: nil,
                pending_rulepack_candidates: nil,
                pr_collector_enabled: nil,
                pr_collector_provider: nil,
                open_watched_prs: nil,
                atlas_auto_learn_enabled: nil
            )
        }
    }

    func hasSameVisibleContent(as other: MenuBarSnapshot?) -> Bool {
        guard let other = other else { return false }
        return machine_name == other.machine_name
            && primary_workspace == other.primary_workspace
            && just_hit_knowledge == other.just_hit_knowledge
            && last_hit_ago == other.last_hit_ago
            && host == other.host
            && totals == other.totals
            && workspaces == other.workspaces
            && autonomous_learning == other.autonomous_learning
            && gas_gauge == other.gas_gauge
            && time_gauge == other.time_gauge
            && investigation_time == other.investigation_time
            && learning_today == other.learning_today
            && frequent_knowledge == other.frequent_knowledge
            && live_sessions == other.live_sessions
            && recent_activity == other.recent_activity
    }
}

struct KnowledgeDetailSection: Decodable, Identifiable {
    var id: String { label }
    let label: String
    let icon: String
    let body: String
}

struct KnowledgeAnchorDetail: Decodable, Identifiable {
    var id: String { "\(path):\(sha256_short)" }
    let path: String
    let full_path: String?
    let sha256_short: String
    let symbols: [String]
    let status: String
    let status_label: String
}

struct KnowledgeUsageSummary: Decodable {
    let hit_count: Int
    let last_hit_ago: String
    let updated_ago: String
}

struct KnowledgeTokenSummary: Decodable {
    let acquisition_tokens: Int
    let acquisition_formatted: String
    let injected_tokens: Int
    let saved_per_hit: Int
    let saved_per_hit_formatted: String
    let cumulative_saved_tokens: Int
    let cumulative_saved_formatted: String
    let basis: String
    let basis_label: String
}

struct KnowledgeItemDetail: Decodable {
    let schema: String
    let kind: String
    let badge: String
    let id: String
    let workspace: String
    let title: String
    let reading: KnowledgeReadingGuide
    let version: Int
    let lifecycle: String
    let integrity_status: String
    let integrity_label: String
    let tags: [String]
    let tokens: KnowledgeTokenSummary
    let investigation_time: InvestigationReport?
    let sections: [KnowledgeDetailSection]
    let anchors: [KnowledgeAnchorDetail]
    let usage: KnowledgeUsageSummary
    let copy_markdown: String
}

struct RelatedEvidence: Decodable, Identifiable {
    let subject, workspace, title: String
    var id: String { subject }
}

struct KnowledgeReadingGuide: Decodable {
    let title, note: String
    let steps: [String]
    let guide, supporting: [KnowledgeDetailSection]
    let ask: String?
    let feedback: String?
    let related_claims: [RelatedEvidence]
}

private struct MemoFeedbackReceipt: Decodable {
    let status, rating: String
}

struct SelectedKnowledgeRef: Equatable {
    let kind: String
    let subject: String
    let workspace: String?
    let fallbackTitle: String

    var cacheKey: String {
        "\(kind):\(workspace ?? ""):\(subject)"
    }
}

enum KnowledgeCategory: String, Decodable {
    case memo, claim, solution

    var title: String {
        switch self {
        case .memo: return "可复用的经验"
        case .claim: return "证据库"
        case .solution: return "可交给机器的任务"
        }
    }

    var introduction: String {
        switch self {
        case .memo: return "先看什么时候适用，再看下一步怎么做。"
        case .claim: return "每条都是一次有条件的验证。相同标题也可能来自不同任务。"
        case .solution: return "这些流程已有验证记录。点开查看机器会做什么，不会执行。"
        }
    }
}

struct KnowledgeCatalog: Decodable {
    struct Item: Decodable, Identifiable {
        let workspace: String
        let subject: String
        let title: String
        let display_title, preview: String
        let kind: KnowledgeCategory?
        var id: [String] { [kind?.rawValue ?? "", workspace, subject] }
    }

    let kind: KnowledgeCategory
    let items: [Item]
}

enum DashboardList: Equatable {
    case overview, hits, time, teams, feishu, dream, workspaces, learning, autonomous, catalog(KnowledgeCategory)

    var backTitle: String {
        switch self {
        case .overview: return "返回首页"
        case .learning: return "返回学习回顾"
        case .autonomous: return "返回自主项目经验"
        case .hits: return "返回 24h 明细"
        case .time: return "返回时间明细"
        case .teams: return "返回 Teams 接力"
        case .feishu: return "返回飞书接力"
        case .dream: return "返回空闲自动整理"
        case .workspaces: return "返回工作区列表"
        case .catalog(let kind): return "返回\(kind.title)"
        }
    }
}

private func durationText(_ ms: Int?) -> String {
    guard let ms = ms else { return "未知" }
    let seconds = abs(ms) / 1000
    if seconds >= 3600 { return "\(seconds / 3600) 小时 \(seconds % 3600 / 60) 分" }
    if seconds >= 60 { return "\(seconds / 60) 分 \(seconds % 60) 秒" }
    return seconds == 0 && ms != 0 ? "不到 1 秒" : "\(seconds) 秒"
}

private func comparisonText(_ ms: Int?) -> String {
    guard let ms = ms else { return "暂不可比" }
    if ms == 0 { return "持平" }
    return (ms > 0 ? "少花 " : "多花 ") + durationText(ms)
}

struct InvestigationSummary: Decodable, Equatable {
    let compared: Int
    let unknown: Int
    let timed_net_ms: Int?
    let estimated_net_ms: Int?

    var net: Int? { compared == 0 ? nil : (timed_net_ms ?? 0) + (estimated_net_ms ?? 0) }
}

struct InvestigationReport: Decodable {
    struct Record: Decodable, Identifiable {
        let workspace, episode, role, kind, subject, title, endpoint, case_key, proof, recorded_at: String
        let version: Int
        let active_ms, baseline_ms, net_ms: Int?
        let basis: String
        let baseline_basis: String?
        var id: [String] { [workspace, episode] }
        var isBaseline: Bool { role == "baseline" }

        private func timeLabel(_ ms: Int?, _ source: String?) -> String {
            guard let ms = ms else { return "未知" }
            return durationText(ms) + (source == "estimated" ? "（估算）" : "（计时）")
        }

        var comparison: String {
            if isBaseline { return "首次耗时 " + timeLabel(active_ms, basis) }
            return "首次 \(timeLabel(baseline_ms, baseline_basis)) → 本次 \(timeLabel(active_ms, basis))"
        }
        var evidence: String {
            let goal = endpoint == "diagnosis" ? "确认根因" : "验证结果"
            let source: String
            if proof == "bundle" {
                source = "导入的基线"
            } else if proof == "user" {
                source = "手动秒表确认"
            } else if proof.hasPrefix("hook:") {
                source = "Hook 自动采集"
            } else if proof == "auto:session" {
                source = "首次排障会话计时"
            } else if proof.hasPrefix("auto:") {
                source = "源码锚点估算基线"
            } else {
                source = "本机契约验证"
            }
            return "\(goal) · \(source) · v\(version) · 条件 \(case_key.prefix(8))"
        }
    }

    let records: [Record]
}

struct HitsByKind: Decodable {
    let memo: Int
    let claim: Int
    let solution: Int
}

struct HitsChannelStat: Decodable, Identifiable {
    var id: String { key }
    let key: String
    let label: String
    let count: Int
}

struct HitsTopItem: Decodable, Identifiable {
    var id: String { "\(kind):\(workspace):\(subject)" }
    let kind: String
    let badge: String
    let subject: String
    let workspace: String
    let title: String
    let hit_count: Int
    let sessions_count: Int
    let last_hit_ago: String
    let acquisition_tokens: Int
    let acquisition_formatted: String
    let window_saved_tokens: Int
    let window_saved_formatted: String
}

struct HitsEventItem: Decodable, Identifiable {
    let id: String
    let kind: String
    let badge: String
    let subject: String
    let workspace: String
    let title: String
    let version: Int
    let channel_key: String
    let channel_label: String
    let session_short: String
    let task_title: String
    let query: String
    let local_time: String
    let time_ago: String
    let occurred_at: String
    let saved_tokens: Int
    let saved_formatted: String
    let acquisition_formatted: String
}

struct HitsBreakdownReport: Decodable {
    let schema: String
    let window_hours: Int
    let window_hits: Int
    let total_hits: Int
    let window_saved_tokens: Int
    let window_saved_formatted: String
    let total_saved_tokens: Int
    let total_saved_formatted: String
    let window_injected_tokens: Int
    let roi_multiple: Double
    let distinct_items: Int
    let distinct_sessions: Int
    let by_kind: HitsByKind
    let channels: [HitsChannelStat]
    let top_items: [HitsTopItem]
    let events: [HitsEventItem]
    let recent_fallback_events: [HitsEventItem]
    let copy_markdown: String
}

struct BundleExportCounts: Decodable {
    let memos: Int
    let claims: Int
    let solutions: Int
    let themes: Int
    let acquisition_tokens: Int
}

struct BundleExportManifest: Decodable {
    let workspace: String
    let counts: BundleExportCounts
}

struct BundleExportResponse: Decodable {
    let status: String
    let bundle_path: String
    let size_bytes: Int
    let manifest: BundleExportManifest
}

struct BundleImportCounts: Decodable {
    let imported: Int
    let fast_forwarded: Int
    let noop: Int
    let conflicts: Int
    let applicable: Int
    let soft_drift: Int
    let branch_mismatch: Int
    let inherited_acquisition_tokens: Int
}

struct BundleImportResponse: Decodable {
    let status: String
    let workspace: String
    let origin_machine: String
    let counts: BundleImportCounts
}

struct MenuBarUpdateResponse: Decodable {
    let status: String
    let before_sha: String?
    let after_sha: String?
    let commits_pulled: Int?
    let relaunch_required: Bool?
    let relaunch_argv: [String]?
    let message: String
}

struct WorkspaceAddResponse: Decodable {
    struct Entry: Decodable {
        let workspace: String
        let root: String
        let platform: String
    }

    let status: String
    let added: [Entry]?
    let already_registered: [Entry]?
    let total_workspaces: Int?
    let message: String
}

struct WorkspaceRemoveResponse: Decodable {
    let status: String
    let workspace: String
    let total_workspaces: Int?
    let message: String
}

private func extractDroppedFileURLs(
    from providers: [NSItemProvider],
    completion: @escaping ([URL]) -> Void
) -> Bool {
    let matching = providers.filter { $0.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) }
    guard !matching.isEmpty else { return false }
    let lock = NSLock()
    var collected: [URL] = []
    let group = DispatchGroup()

    for provider in matching {
        group.enter()
        provider.loadItem(forTypeIdentifier: UTType.fileURL.identifier, options: nil) { item, _ in
            defer { group.leave() }
            var rawURL: URL? = nil
            if let url = item as? URL {
                rawURL = url
            } else if let nsurl = item as? NSURL {
                rawURL = nsurl as URL
            } else if let data = item as? Data {
                rawURL = URL(dataRepresentation: data, relativeTo: nil)
            } else if let str = item as? String {
                rawURL = str.hasPrefix("file://") ? URL(string: str) : URL(fileURLWithPath: str)
            }
            if let resolved = rawURL.map({ (($0 as NSURL).filePathURL ?? $0).standardizedFileURL }) {
                lock.lock()
                collected.append(resolved)
                lock.unlock()
            }
        }
    }

    group.notify(queue: .main) {
        completion(collected)
    }
    return true
}

private func abbreviateHomePath(_ rawPath: String) -> String {
    guard !rawPath.isEmpty else { return "" }
    let home = NSHomeDirectory()
    if rawPath == home {
        return "~"
    }
    if rawPath.hasPrefix(home + "/") {
        return "~" + String(rawPath.dropFirst(home.count))
    }
    return rawPath
}

// MARK: - CLI Configuration

struct RuntimeCLI {
    let homePath: String
    let pythonBin: String
    let llrScript: String

    static func parseFromCommandLine() -> RuntimeCLI {
        let args = CommandLine.arguments
        var home = (NSHomeDirectory() as NSString).appendingPathComponent(".local-learning-runtime")
        var py = "/usr/bin/python3"
        var llr = ""
        var idx = 1
        while idx < args.count {
            switch args[idx] {
            case "--home" where idx + 1 < args.count:
                home = args[idx + 1]
                idx += 2
            case "--python" where idx + 1 < args.count:
                py = args[idx + 1]
                idx += 2
            case "--llr" where idx + 1 < args.count:
                llr = args[idx + 1]
                idx += 2
            default:
                idx += 1
            }
        }
        return RuntimeCLI(homePath: home, pythonBin: py, llrScript: llr)
    }

    func executeJSON(_ subargs: [String], input: String? = nil) -> Data? {
        guard !llrScript.isEmpty else { return nil }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonBin)
        proc.arguments = [llrScript, "--home", homePath] + subargs
        let outPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = FileHandle.nullDevice
        let stdin = input.map { _ in Pipe() }
        if let stdin = stdin { proc.standardInput = stdin }
        do {
            try proc.run()
            if let stdin = stdin, let input = input {
                let writer = stdin.fileHandleForWriting
                defer { try? writer.close() }
                try writer.write(contentsOf: Data(input.utf8))
            }
        } catch {
            return nil
        }
        let data = outPipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        guard proc.terminationStatus == 0 || proc.terminationStatus == 2 else {
            return nil
        }
        return data
    }
}

// MARK: - Observable Store

@MainActor
final class DashboardViewModel: ObservableObject {
    @Published var snapshot: MenuBarSnapshot?
    @Published var selectedTab: Int = 0
    @Published var isBusyAction: Bool = false
    @Published var isUpdating: Bool = false
    @Published var toastMessage: String = ""
    @Published var popoverVisible: Bool = false
    @Published var selectedRef: SelectedKnowledgeRef? = nil
    @Published var selectedDetail: KnowledgeItemDetail? = nil
    @Published var isLoadingDetail: Bool = false
    @Published var detailError: String? = nil
    @Published var listScreen: DashboardList = .overview
    @Published var preferredLearningWorkspace: String? = nil
    @Published var inspectedKindInfo: KnowledgeKindInfo? = nil
    @Published var catalogRevision = 0
    @Published private(set) var evidenceOrigin: SelectedKnowledgeRef?
    @Published var hitsSubTab: Int = 0
    @Published var hitsReport: HitsBreakdownReport? = nil
    @Published var isLoadingHits: Bool = false
    @Published var hitsError: String? = nil
    @Published var panelHeight: CGFloat = DashboardPanelMetrics.preferredHeight
    // Retain the public ID across panel dismissals while fetching the secret in the browser.
    var feishuAppIDDraft: String?
    // The popover can disappear while the user confirms on their phone.
    @Published fileprivate private(set) var feishuScan = FeishuScan.idle
    private var feishuProcess: Process?

    let cli: RuntimeCLI
    var onStatusBarChange: ((MenuBarSnapshot?) -> Void)?
    var onSuspendAutoDismiss: ((Bool) -> Void)?
    private var timer: Timer?
    private var fetchInFlight = false
    private var detailCache: [String: KnowledgeItemDetail] = [:]
    // Reopening a memo while its rating is saving must read after the write.
    private let detailQueue = DispatchQueue(label: "com.noomesh.menubar.detail", qos: .userInitiated)
    private var detailRequest = UUID()
    private var pinnedSessionOrder: [String] = []

    var isShowingDetail: Bool {
        selectedRef != nil
    }

    init(cli: RuntimeCLI) {
        self.cli = cli
    }

    func startFeishuScan() {
        guard !isBusyAction, feishuProcess == nil, snapshot?.host.feishu?.configured == false else { return }
        feishuAppIDDraft = nil
        let process = Process()
        let output = Pipe()
        process.executableURL = URL(fileURLWithPath: cli.pythonBin)
        process.arguments = [cli.llrScript, "--home", cli.homePath, "feishu-connect", "--approve"]
        process.standardInput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        process.standardOutput = output
        feishuProcess = process
        feishuScan = .preparing

        Task { [self, process] in
            guard feishuProcess === process else { return }
            do {
                try await Task.detached(priority: .userInitiated) { try process.run() }.value
                // Cancellation or retry may have happened during process launch.
                guard feishuProcess === process else {
                    if process.isRunning { process.terminate() }
                    return
                }
                for try await line in output.fileHandleForReading.bytes.lines {
                    guard feishuProcess === process else { return }
                    let event = try JSONDecoder().decode(FeishuConnectEvent.self, from: Data(line.utf8))
                    switch event.status {
                    case .preparing: feishuScan = .preparing
                    case .installing: feishuScan = .installing
                    case .waiting:
                        let image = await Task.detached(priority: .userInitiated) { event.qrImage() }.value
                        guard feishuProcess === process else { return }
                        guard let image = image, let seconds = event.expires_at else {
                            stopFeishuScan(.failed("无法生成飞书二维码，请重试。"))
                            return
                        }
                        let expiry = Date(timeIntervalSince1970: seconds)
                        feishuScan = .waiting(image, expiry)
                        let deadline = DispatchWallTime.now() + max(0, expiry.timeIntervalSinceNow)
                        DispatchQueue.main.asyncAfter(wallDeadline: deadline) { [weak self, weak process] in
                            guard let self = self, let process = process, self.feishuProcess === process,
                                  case .waiting(_, expiry) = self.feishuScan else { return }
                            self.stopFeishuScan(.failed("二维码已过期，请重新扫码。"))
                        }
                    case .connected:
                        feishuProcess = nil
                        let message = event.message ?? "扫码成功，正在同步飞书设置。"
                        feishuScan = snapshot?.host.feishu?.configured == true ? .idle : .connected(message)
                        showTemporaryToast(message)
                        refreshNow(allowReorder: false)
                        return
                    case .error:
                        feishuProcess = nil
                        feishuScan = .failed(event.message ?? "未能连接飞书，请重试。")
                        return
                    }
                }
            } catch {
                // Never surface pipe contents or the temporary authorization URL.
            }
            if feishuProcess === process {
                stopFeishuScan(.failed("飞书连接中断，请检查网络后重试。"))
            }
        }
    }

    func cancelFeishuScan() {
        stopFeishuScan(.idle)
    }

    private func stopFeishuScan(_ state: FeishuScan) {
        if let process = feishuProcess, process.isRunning { process.terminate() }
        feishuProcess = nil
        feishuScan = state
    }

    func startPolling() {
        // A login launch may precede the first IDE request. Keep periodic HUD reads passive.
        let localCLI = cli
        DispatchQueue.global(qos: .utility).async {
            _ = localCLI.executeJSON(["feishu-start-if-enabled"])
        }
        refreshNow(allowReorder: true)
        scheduleTimer(interval: 8.0)
    }

    func setPopoverVisible(_ visible: Bool) {
        popoverVisible = visible
        if visible {
            pinnedSessionOrder.removeAll()
            refreshNow(allowReorder: true)
            scheduleTimer(interval: 2.5)
        } else {
            pinnedSessionOrder.removeAll()
            scheduleTimer(interval: 8.0)
        }
    }

    private func scheduleTimer(interval: TimeInterval) {
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self = self else { return }
                self.refreshNow(allowReorder: !self.popoverVisible)
            }
        }
    }

    private func stabilizeSessionOrder(_ incoming: [LiveSessionItem], allowReorder: Bool) -> [LiveSessionItem] {
        if allowReorder || pinnedSessionOrder.isEmpty {
            pinnedSessionOrder = incoming.map(\.session)
            return incoming
        }
        var byId: [String: LiveSessionItem] = [:]
        for item in incoming {
            byId[item.session] = item
        }
        var ordered: [LiveSessionItem] = []
        var keptIds: [String] = []
        for sid in pinnedSessionOrder {
            if let existing = byId.removeValue(forKey: sid) {
                ordered.append(existing)
                keptIds.append(sid)
            }
        }
        for item in incoming where byId[item.session] != nil {
            ordered.append(item)
            keptIds.append(item.session)
        }
        pinnedSessionOrder = keptIds
        return ordered
    }

    func refreshNow(allowReorder: Bool = true) {
        guard !fetchInFlight else { return }
        fetchInFlight = true
        let localCLI = cli
        let needHits = listScreen == .hits
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let data = localCLI.executeJSON(["menubar-snapshot"])
            let decoded: MenuBarSnapshot?
            if let data = data {
                decoded = try? JSONDecoder().decode(MenuBarSnapshot.self, from: data)
            } else {
                decoded = nil
            }
            var refreshedHits: HitsBreakdownReport? = nil
            if needHits, let hData = localCLI.executeJSON(["menubar-hits", "--hours", "24"]) {
                refreshedHits = try? JSONDecoder().decode(HitsBreakdownReport.self, from: hData)
            }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.fetchInFlight = false
                if var decoded = decoded {
                    if decoded.host.feishu?.configured == true, case .connected = self.feishuScan {
                        self.feishuScan = .idle
                    }
                    decoded.live_sessions = self.stabilizeSessionOrder(
                        decoded.live_sessions,
                        allowReorder: allowReorder
                    )
                    self.onStatusBarChange?(decoded)
                    if !decoded.hasSameVisibleContent(as: self.snapshot) {
                        var txn = Transaction()
                        txn.disablesAnimations = true
                        withTransaction(txn) {
                            self.snapshot = decoded
                        }
                    }
                }
                if let refreshedHits = refreshedHits {
                    self.hitsReport = refreshedHits
                }
            }
        }
    }

    func toggleCaptureHints(workspace: String, enable: Bool) {
        guard !isBusyAction, !workspace.isEmpty else { return }
        isBusyAction = true
        let localCLI = cli
        Task {
            let ok = await Task.detached(priority: .userInitiated) {
                let args = ["capture-hints", enable ? "enable" : "disable", "--workspace", workspace, "--approve"]
                guard let data = localCLI.executeJSON(args),
                      let result = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
                return result["workspace"] as? String == workspace && result["status"] as? String == (enable ? "ENABLED" : "DISABLED")
            }.value
            isBusyAction = false
            catalogRevision += 1
            showTemporaryToast(ok ? (enable ? "已开启本地收尾提醒" : "已关闭本地收尾提醒") : "请核对工作区授权后重试")
        }
    }

    func openLearningPage(workspace: String, days: Int) {
        guard !workspace.isEmpty, !isBusyAction else { return }
        isBusyAction = true
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["learning-open", "--workspace", workspace, "--days", String(days)])
            let response = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let ok = response?["opened"] as? Bool == true && response?["workspace"] as? String == workspace
            DispatchQueue.main.async {
                self?.isBusyAction = false
                self?.showTemporaryToast(ok ? "已打开本地学习页" : "未能打开学习页，请重试")
            }
        }
    }

    func openPortal() {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = "正在生成并打开本地知识门户..."
        let localCLI = cli
        let ws = snapshot?.primary_workspace
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var args = ["menubar-open-portal"]
            if let ws = ws, !ws.isEmpty {
                args += ["--workspace", ws]
            }
            _ = localCLI.executeJSON(args)
            DispatchQueue.main.async {
                self?.isBusyAction = false
                self?.showTemporaryToast("已在浏览器打开本地知识门户")
            }
        }
    }

    func runDreamPass() {
        guard !isBusyAction else { return }
        guard let ws = snapshot?.primary_workspace, !ws.isEmpty else {
            showTemporaryToast("暂无已注册工作区可整理")
            return
        }
        isBusyAction = true
        toastMessage = "正在巡检源码锚点与离线整理..."
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            _ = localCLI.executeJSON(["dream-pass", "--workspace", ws, "--apply", "--approve"])
            DispatchQueue.main.async {
                self?.isBusyAction = false
                self?.showTemporaryToast("已完成离线锚点巡检与整理")
                self?.refreshNow()
            }
        }
    }

    func togglePrCollector(workspace: String, enable: Bool) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = enable ? "正在开启 \(workspace) 自动 PR 采集…" : "正在关闭 \(workspace) 自动 PR 采集…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let args = ["pr-collector", enable ? "enable" : "disable", "--workspace", workspace, "--approve"]
            let data = localCLI.executeJSON(args)
            let ok: Bool = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let st = obj["status"] as? String else { return false }
                return st == "ENABLED" || st == "DISABLED" || st == "NOT_FOUND"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(
                    ok ? (enable ? "已开启 \(workspace) 自动采集 PR 经验" : "已关闭 \(workspace) 自动采集")
                       : "操作失败：请确认该目录为 GitHub/ADO 仓库"
                )
                self.refreshDashboardAndList()
            }
        }
    }

    func runPrCollectorNow(workspace: String) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = "正在增量拉取 \(workspace) 近期合入 PR…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["pr-collector", "run", "--workspace", workspace, "--max-prs", "10"])
            let msg: String = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let st = obj["status"] as? String else { return "增量拉取失败，请检查网络或 CLI 登录状态" }
                if st.hasPrefix("SKIPPED_") {
                    return "已跳过：\(obj["reason"] as? String ?? st)"
                }
                let prs = obj["scanned_prs"] as? Int ?? 0
                let pairs = obj["distilled_pairs"] as? Int ?? 0
                return "完成：扫过 \(prs) 个新 PR，沉淀 \(pairs) 条 PR 评审经验"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func reconcileDpoNow(workspace: String) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = "正在体检 \(workspace) 评审对照活性与硬门禁草稿…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["repo-prior", "reconcile", "--workspace", workspace, "--apply", "--approve"])
            let msg: String = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let meta = obj["metabolism"] as? [String: Any],
                      let promo = obj["rulepack_promotion"] as? [String: Any] else { return "经验库体检失败" }
                let act = meta["active"] as? Int ?? 0
                let st = meta["stale"] as? Int ?? 0
                let pend = promo["pending_total"] as? Int ?? 0
                return "体检完成：有效 \(act) · 已过期 \(st) · 待审门禁 \(pend)"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func syncRepoAtlasNow(workspace: String) {
        guard !isBusyAction, !workspace.isEmpty else { return }
        isBusyAction = true
        toastMessage = "正在同步 \(workspace) 仓库知识周期表…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["repo-atlas", "sync", "--workspace", workspace])
            let msg: String = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let total = obj["total_slots"] as? Int else { return "周期表同步失败" }
                let pct = obj["completeness_pct"] as? Double ?? 0.0
                return "周期表已更新：\(total) 格 · 认知完整度 \(String(format: "%.0f", pct))%"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func toggleAtlasAutoLearn(workspace: String, enable: Bool) {
        guard !isBusyAction, !workspace.isEmpty else { return }
        isBusyAction = true
        toastMessage = enable ? "正在开启 \(workspace) 周期表自动研学…" : "正在关闭 \(workspace) 周期表自动研学…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let args = ["repo-atlas", "auto-learn", enable ? "enable" : "disable", "--workspace", workspace, "--approve"]
            let data = localCLI.executeJSON(args)
            let msg: String = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let isOn = obj["enabled"] as? Bool else { return "操作失败，请核对工作区授权" }
                let backend = obj["backend"] as? String ?? "active_session_only"
                if !isOn { return "已关闭 \(workspace) 周期表自动研学" }
                return backend == "active_session_only"
                    ? "已开启：日常会话中自动逐格精读补课并点亮周期表"
                    : "已开启：空闲后台（\(backend)）+ 日常会话双引擎自动研学"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func toggleAllAtlasAutoLearn(enable: Bool) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = enable ? "正在开启全部工作区自动学习…" : "正在关闭自动学习…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let args = ["repo-atlas", "auto-learn", enable ? "enable" : "disable", "--all", "--approve"]
            let data = localCLI.executeJSON(args)
            let msg: String = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let isOn = obj["enabled"] as? Bool else { return "自动学习切换失败，请重试" }
                let cnt = obj["enabled_count"] as? Int ?? 0
                let total = obj["total_workspaces"] as? Int ?? 0
                if !isOn {
                    return "已关闭全部工作区自动学习（已学经验保留）"
                }
                return "已开启自动学习（\(cnt)/\(total) 仓 · 会话自动补课 + 空闲周期表进化）"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func learnNextAtlasSlotNow(workspace: String) {
        guard !isBusyAction, !workspace.isEmpty else { return }
        isBusyAction = true
        toastMessage = "正在定向研学 \(workspace) 下一个周期表空格…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["repo-atlas", "learn", "--workspace", workspace, "--approve"])
            let msg: String = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let st = obj["status"] as? String else { return "研学触发失败" }
                let title = obj["title"] as? String ?? obj["slot_id"] as? String ?? ""
                if st == "LEARNED" {
                    return "已点亮「\(title)」→ \(obj["maturity_label"] as? String ?? "精读认知")"
                }
                if st == "ALL_SLOTS_EXPLORED" {
                    return "本仓周期表全部槽位均已完成精读！"
                }
                if st == "DEFERRED_TO_ACTIVE_SESSION" {
                    return "已锁定下一格「\(title)」：将在活跃 VS Code/Codex 会话中自动精读落库"
                }
                return "研学未完成：\(obj["reason"] as? String ?? st)"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func openRepoAtlasPage(workspace: String) {
        guard !isBusyAction, !workspace.isEmpty else { return }
        isBusyAction = true
        toastMessage = "正在生成并打开 \(workspace) 完整知识架构图谱…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["repo-atlas", "open", "--workspace", workspace])
            let ok: Bool = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
                return (obj["output"] as? String)?.isEmpty == false
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(ok ? "已在浏览器打开仓库知识架构图谱" : "生成知识架构图谱失败，请重试")
            }
        }
    }

    func evolveWorkspaceNow(workspace: String) {
        guard !isBusyAction, !workspace.isEmpty else { return }
        isBusyAction = true
        toastMessage = "正在增量进化 \(workspace)（拉取最新 PR + 精读剪枝 + 刷新图谱）…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["repo-loop", "evolve", "--workspace", workspace, "--fetch-prs", "--approve"])
            _ = localCLI.executeJSON(["repo-atlas", "open", "--workspace", workspace, "--no-open"])
            let msg: String = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let bm = obj["benchmark"] as? [String: Any] else {
                    return "增量进化 \(workspace) 失败，请确认后台服务已在线"
                }
                let score = bm["convergence_score"] as? Double ?? 0.0
                let clean = bm["merged_clean_pct"] as? Double ?? 0.0
                let studies = obj["studies_completed"] as? Int ?? 0
                let stripped = obj["fp_patterns_stripped"] as? Int ?? 0
                let harvest = obj["harvest"] as? [String: Any]
                let pulledPairs = harvest?["distilled_pairs"] as? Int ?? 0
                let pulledPrs = harvest?["scanned_prs"] as? Int ?? 0
                return "已进化 \(workspace)：收敛 \(String(format: "%.1f", score))% · 零误报 \(String(format: "%.1f", clean))%（拉取 \(pulledPrs) PR/+\(pulledPairs) 对照 · 精读 +\(studies) · 剪枝 \(stripped)）"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func evolveAllWorkspacesNow() {
        let targets = (snapshot?.autonomous_learning?.workspace_evolutions ?? [])
            .map(\.workspace)
            .filter { !$0.isEmpty }
        guard !isBusyAction, !targets.isEmpty else { return }
        isBusyAction = true
        toastMessage = "正在批量增量进化 \(targets.count) 个仓库（含拉取最新 PR）…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var okCount = 0
            var totalStudies = 0
            var totalStripped = 0
            var totalPairs = 0
            for ws in targets {
                if let data = localCLI.executeJSON(["repo-loop", "evolve", "--workspace", ws, "--fetch-prs", "--approve"]),
                   let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                   obj["benchmark"] != nil {
                    okCount += 1
                    totalStudies += obj["studies_completed"] as? Int ?? 0
                    totalStripped += obj["fp_patterns_stripped"] as? Int ?? 0
                    if let h = obj["harvest"] as? [String: Any] {
                        totalPairs += h["distilled_pairs"] as? Int ?? 0
                    }
                    _ = localCLI.executeJSON(["repo-atlas", "open", "--workspace", ws, "--no-open"])
                }
            }
            let msg = "已完成 \(okCount)/\(targets.count) 仓进化（拉取 +\(totalPairs) 对照 · 精读 +\(totalStudies) PR · 剪枝 \(totalStripped)）"
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func approveRulepackCandidate(workspace: String, candidateId: String, specSha256: String, severity: String) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = "正在升格为 \(severity) 硬门禁…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON([
                "rulepack-candidates", "approve", candidateId,
                "--workspace", workspace,
                "--severity", severity,
                "--expected-spec-sha256", specSha256,
                "--approve"
            ])
            let ok: Bool = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
                return (obj["status"] as? String) == "APPROVED"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(ok ? "已批准并生效为 \(severity) 结构门禁" : "批准失败（草稿可能已变更，请刷新后重试）")
                self.refreshDashboardAndList()
            }
        }
    }

    func dismissRulepackCandidate(workspace: String, candidateId: String) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = "正在忽略此门禁草稿…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON([
                "rulepack-candidates", "dismiss", candidateId,
                "--workspace", workspace, "--approve"
            ])
            let ok: Bool = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
                return (obj["status"] as? String) == "DISMISSED"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(ok ? "已忽略该候选规则" : "忽略失败")
                self.refreshDashboardAndList()
            }
        }
    }

    func retrospectSelfPrNow(workspace: String, repository: String, prNumber: Int) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = "正在复盘 PR #\(prNumber) 评审返工…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var args = ["pr-retrospect", "run", "--workspace", workspace, "--pr", String(prNumber)]
            if !repository.isEmpty {
                args += ["--repository", repository]
            }
            let data = localCLI.executeJSON(args)
            let msg: String = {
                guard let data = data,
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let st = obj["status"] as? String else { return "复盘失败，请检查网络或 CLI 鉴权" }
                if st == "OK" || st == "PARTIAL" {
                    let pairs = obj["distilled_pairs"] as? Int ?? 0
                    return "PR #\(prNumber) 复盘完成：沉淀 \(pairs) 条高权重返工经验"
                }
                return "复盘跳过：\(obj["reason"] as? String ?? st)"
            }()
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.showTemporaryToast(msg)
                self.refreshDashboardAndList()
            }
        }
    }

    func setAutoDream(enabled: Bool) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = enabled ? "正在开启空闲自动整理…" : "正在关闭空闲自动整理…"
        let localCLI = cli
        let ws = snapshot?.primary_workspace
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var args = ["authorize-local"]
            if let ws = ws, !ws.isEmpty {
                args += ["--workspace", ws]
            }
            args += [enabled ? "--auto-dream-source" : "--no-auto-dream-source", "--approve"]
            let data = localCLI.executeJSON(args)
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                if data != nil {
                    self.showTemporaryToast(enabled ? "已开启空闲自动整理 🌙" : "已关闭空闲自动整理")
                    self.refreshNow()
                } else {
                    self.showTemporaryToast("切换空闲自动整理状态失败")
                }
            }
        }
    }

    func setTeamsAllowPrivateNetwork(allowed: Bool) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = allowed ? "正在临时强制开启 Teams 远程接力…" : "正在恢复内网无公网 IP 自动关闭…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let flag = allowed ? "--allow-private-ip" : "--auto-pause-private-ip"
            let data = localCLI.executeJSON(["teams-network", flag, "--approve"])
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                if data != nil {
                    self.showTemporaryToast(
                        allowed ? "已临时强制开启 Teams 远程接力 📱" : "已恢复内网无公网 IP 自动关闭保护"
                    )
                    self.refreshNow()
                } else {
                    self.showTemporaryToast("切换 Teams 内网保护策略失败")
                }
            }
        }
    }

    func updateToLatest() {
        guard !isBusyAction else { return }
        isBusyAction = true
        isUpdating = true
        toastMessage = "正在检查并更新到最新版本…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["menubar-update", "--approve"])
            let decoded: MenuBarUpdateResponse? = data.flatMap {
                try? JSONDecoder().decode(MenuBarUpdateResponse.self, from: $0)
            }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                self.isUpdating = false
                guard let resp = decoded else {
                    self.showTemporaryToast("更新失败，请检查网络或本地仓库状态")
                    return
                }
                if resp.relaunch_required == true,
                   let argv = resp.relaunch_argv,
                   !argv.isEmpty {
                    self.toastMessage = resp.message
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.45) {
                        relaunchMenuBarProcess(argv: argv)
                    }
                    return
                }
                self.detailCache.removeAll()
                self.showTemporaryToast(resp.message)
                self.refreshDashboardAndList()
            }
        }
    }

    func shareBundleViaAirDrop() {
        guard !isBusyAction else { return }
        guard let ws = snapshot?.primary_workspace, !ws.isEmpty else {
            showTemporaryToast("暂无已注册工作区可导出")
            return
        }
        isBusyAction = true
        toastMessage = "正在打包 .noomesh 可共享经验包…"
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["bundle-export", "--workspace", ws, "--approve"])
            let decoded: BundleExportResponse? = data.flatMap {
                try? JSONDecoder().decode(BundleExportResponse.self, from: $0)
            }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                guard let exp = decoded else {
                    self.showTemporaryToast("导出 .noomesh 经验包失败")
                    return
                }
                let fileURL = URL(fileURLWithPath: exp.bundle_path)
                let totalItems = exp.manifest.counts.memos + exp.manifest.counts.claims + exp.manifest.counts.solutions
                self.onSuspendAutoDismiss?(true)
                if let airDrop = NSSharingService(named: .sendViaAirDrop) {
                    airDrop.perform(withItems: [fileURL])
                    self.showTemporaryToast("已唤起 AirDrop（含 \(totalItems) 条经验契约）")
                } else {
                    NSWorkspace.shared.activateFileViewerSelecting([fileURL])
                    self.showTemporaryToast("已在访达选中 .noomesh 包，可右键隔空投送")
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) { [weak self] in
                    self?.onSuspendAutoDismiss?(false)
                }
            }
        }
    }

    func pickAndImportBundle() {
        guard !isBusyAction else { return }
        onSuspendAutoDismiss?(true)
        let openPanel = NSOpenPanel()
        openPanel.title = "选择要导入的 .noomesh 经验包"
        openPanel.message = "NooMesh 将自动对照本机当前分支源码完成重绑定与符号检定"
        openPanel.prompt = "导入并检定"
        openPanel.canChooseFiles = true
        openPanel.canChooseDirectories = false
        openPanel.allowsMultipleSelection = false
        let downloadsURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        if let downloadsURL = downloadsURL {
            openPanel.directoryURL = downloadsURL
        }
        if let uti = UTType(filenameExtension: "noomesh") {
            openPanel.allowedContentTypes = [uti, .gzip, .data]
        }
        NSApplication.shared.activate(ignoringOtherApps: true)
        let response = openPanel.runModal()
        onSuspendAutoDismiss?(false)
        guard response == .OK, let url = openPanel.url else { return }
        importBundleFile(at: url)
    }

    func importBundleFile(at url: URL) {
        guard !isBusyAction else { return }
        isBusyAction = true
        toastMessage = "正在对照本机源码重检定并导入 \(url.lastPathComponent)…"
        let localCLI = cli
        let ws = snapshot?.primary_workspace
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var args = ["bundle-import", url.path, "--approve"]
            if let ws = ws, !ws.isEmpty {
                args += ["--workspace", ws]
            }
            let data = localCLI.executeJSON(args)
            let decoded: BundleImportResponse? = data.flatMap {
                try? JSONDecoder().decode(BundleImportResponse.self, from: $0)
            }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                if let imp = decoded {
                    self.detailCache.removeAll()
                    let c = imp.counts
                    let added = c.imported + c.fast_forwarded
                    var parts: [String] = ["同步 +\(added) 条"]
                    if c.applicable > 0 { parts.append("\(c.applicable) 可用") }
                    if c.soft_drift > 0 { parts.append("\(c.soft_drift) 软漂移") }
                    if c.branch_mismatch > 0 { parts.append("\(c.branch_mismatch) 跨分支休眠") }
                    if c.conflicts > 0 { parts.append("\(c.conflicts) 待裁决") }
                    if added == 0 && c.noop > 0 { parts = ["已是最新（\(c.noop) 条一致）"] }
                    self.showTemporaryToast("导入完成：" + parts.joined(separator: " · "))
                    self.refreshDashboardAndList()
                } else {
                    self.showTemporaryToast("导入失败：请确认本机已注册对应工作区")
                }
            }
        }
    }

    func pickAndAddWorkspaces() {
        guard !isBusyAction else { return }
        onSuspendAutoDismiss?(true)
        let openPanel = NSOpenPanel()
        openPanel.title = "选择要接入 NooMesh 的项目文件夹"
        openPanel.message = "NooMesh 将自动识别平台类型（Android / iOS / 通用）并开启本地经验保护"
        openPanel.prompt = "添加并点亮"
        openPanel.canChooseFiles = false
        openPanel.canChooseDirectories = true
        openPanel.allowsMultipleSelection = true
        NSApplication.shared.activate(ignoringOtherApps: true)
        let response = openPanel.runModal()
        onSuspendAutoDismiss?(false)
        guard response == .OK, !openPanel.urls.isEmpty else { return }
        addWorkspaces(urls: openPanel.urls)
    }

    func handleWorkspaceDrop(_ providers: [NSItemProvider]) -> Bool {
        extractDroppedFileURLs(from: providers) { [weak self] urls in
            guard let self = self, !urls.isEmpty else { return }
            if urls.count == 1 && urls[0].pathExtension.lowercased() == "noomesh" {
                self.importBundleFile(at: urls[0])
                return
            }
            self.addWorkspaces(urls: urls)
        }
    }

    func addWorkspaces(urls: [URL]) {
        guard !isBusyAction, !urls.isEmpty else { return }
        isBusyAction = true
        let folderName = urls.count == 1 ? urls[0].lastPathComponent : "\(urls.count) 个文件夹"
        toastMessage = "正在接入工作区 \(folderName)…"
        let localCLI = cli
        var args = ["menubar-workspace-add"]
        for url in urls {
            args += ["--root", url.path]
        }
        args.append("--approve")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(args)
            let decoded: WorkspaceAddResponse? = data.flatMap {
                try? JSONDecoder().decode(WorkspaceAddResponse.self, from: $0)
            }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                if let resp = decoded {
                    self.showTemporaryToast(resp.message)
                    self.refreshDashboardAndList()
                } else {
                    self.showTemporaryToast("添加工作区失败，请确认拖入的是有效的项目文件夹")
                }
            }
        }
    }

    func removeWorkspace(_ workspaceId: String) {
        guard !isBusyAction, !workspaceId.isEmpty else { return }
        isBusyAction = true
        toastMessage = "正在移除工作区 \(workspaceId)…"
        let localCLI = cli
        let args = ["menubar-workspace-remove", "--workspace", workspaceId, "--approve"]
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(args)
            let decoded: WorkspaceRemoveResponse? = data.flatMap {
                try? JSONDecoder().decode(WorkspaceRemoveResponse.self, from: $0)
            }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isBusyAction = false
                if let resp = decoded {
                    self.showTemporaryToast(resp.message)
                    self.refreshDashboardAndList()
                } else {
                    self.showTemporaryToast("移除工作区失败，请确认当前没有正在执行的机器任务")
                }
            }
        }
    }

    func revealWorkspaceInFinder(_ path: String) {
        guard !path.isEmpty else { return }
        let url = URL(fileURLWithPath: path)
        if FileManager.default.fileExists(atPath: path) {
            NSWorkspace.shared.activateFileViewerSelecting([url])
        } else {
            showTemporaryToast("该目录当前在磁盘上不存在")
        }
    }

    func openKnowledgeDetail(kind: String, subject: String, workspace: String?, fallbackTitle: String,
                             feedback: (rating: String, version: Int)? = nil) {
        let request = UUID()
        detailRequest = request
        let cleanWS = (workspace?.isEmpty == false) ? workspace : nil
        let ref = SelectedKnowledgeRef(
            kind: kind,
            subject: subject,
            workspace: cleanWS,
            fallbackTitle: fallbackTitle
        )
        detailError = nil
        if kind != "memo", let cached = detailCache[ref.cacheKey] {
            selectedDetail = cached
            isLoadingDetail = false
        } else {
            selectedDetail = nil
            isLoadingDetail = true
        }
        withAnimation(.spring(response: 0.28, dampingFraction: 0.85)) {
            selectedRef = ref
        }
        let localCLI = cli
        detailQueue.async { [weak self] in
            if let feedback = feedback, kind == "memo", let ws = cleanWS {
                let result = localCLI.executeJSON(["memo-feedback", subject, "--workspace", ws,
                                                   "--expected-version", String(feedback.version),
                                                   "--rating", feedback.rating, "--approve"])
                let receipt = result.flatMap { try? JSONDecoder().decode(MemoFeedbackReceipt.self, from: $0) }
                let saved = receipt?.status == "RECORDED" && receipt?.rating == feedback.rating
                DispatchQueue.main.async {
                    if saved, self?.listScreen == .learning { self?.catalogRevision += 1 }
                    self?.showTemporaryToast(saved ? "反馈已保存到本机" : "反馈未保存，请核对最新版本后重试")
                }
            }
            var args = ["menubar-item", "--kind", kind, "--subject", subject]
            if let ws = cleanWS {
                args += ["--workspace", ws]
            }
            let data = localCLI.executeJSON(args)
            let decoded: KnowledgeItemDetail?
            if let data = data {
                decoded = try? JSONDecoder().decode(KnowledgeItemDetail.self, from: data)
            } else {
                decoded = nil
            }
            DispatchQueue.main.async {
                guard let self = self, self.detailRequest == request, self.selectedRef == ref else { return }
                self.isLoadingDetail = false
                if let decoded = decoded, decoded.kind == kind, decoded.id == subject,
                   cleanWS == nil || cleanWS == decoded.workspace {
                    if kind != "memo" { self.detailCache[ref.cacheKey] = decoded }
                    self.selectedDetail = decoded
                } else if self.selectedDetail == nil {
                    self.detailError = "未能读取该条本地知识的完整内容"
                }
            }
        }
    }

    func inspectRelatedEvidence(_ item: RelatedEvidence) {
        guard let parent = selectedRef, parent.kind == "memo" else { return }
        evidenceOrigin = parent
        openKnowledgeDetail(kind: "claim", subject: item.subject, workspace: item.workspace, fallbackTitle: item.title)
    }

    func closeKnowledgeDetail() {
        guard selectedRef != nil else { return }
        if let parent = evidenceOrigin {
            evidenceOrigin = nil
            openKnowledgeDetail(kind: parent.kind, subject: parent.subject, workspace: parent.workspace,
                                fallbackTitle: parent.fallbackTitle)
            return
        }
        withAnimation(.spring(response: 0.26, dampingFraction: 0.86)) {
            selectedRef = nil
        }
    }

    func openHitsBreakdown() {
        hitsError = nil
        if hitsReport == nil {
            isLoadingHits = true
        }
        showList(.hits)
        let localCLI = cli
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = localCLI.executeJSON(["menubar-hits", "--hours", "24"])
            let decoded: HitsBreakdownReport?
            if let data = data {
                decoded = try? JSONDecoder().decode(HitsBreakdownReport.self, from: data)
            } else {
                decoded = nil
            }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isLoadingHits = false
                if let decoded = decoded {
                    self.hitsReport = decoded
                } else if self.hitsReport == nil {
                    self.hitsError = "未能读取近 24 小时命中明细"
                }
            }
        }
    }

    func showList(_ destination: DashboardList) {
        withAnimation(.spring(response: 0.26, dampingFraction: 0.86)) {
            listScreen = destination
        }
    }

    func openLearning(workspace: String? = nil) {
        preferredLearningWorkspace = workspace
        showList(.learning)
    }

    func refreshDashboardAndList() {
        catalogRevision += 1
        refreshNow(allowReorder: true)
    }

    func copyHitsReportMarkdown() {
        guard let md = hitsReport?.copy_markdown, !md.isEmpty else { return }
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(md, forType: .string)
        showTemporaryToast("已复制 24h 知识命中报告到剪贴板")
    }

    func showKindDefinition(_ kind: String) {
        withAnimation(.spring(response: 0.24, dampingFraction: 0.88)) {
            inspectedKindInfo = KnowledgeKindInfo.from(kind)
        }
    }

    func dismissKindDefinition() {
        withAnimation(.spring(response: 0.22, dampingFraction: 0.90)) {
            inspectedKindInfo = nil
        }
    }

    func resetDetailWithoutAnimation() {
        inspectedKindInfo = nil
        evidenceOrigin = nil
        selectedRef = nil
        detailError = nil
        isLoadingDetail = false
        if listScreen != .feishu || feishuProcess == nil { listScreen = .overview }
        hitsError = nil
        isLoadingHits = false
    }

    func copySelectedDetailMarkdown() {
        guard let md = selectedDetail?.copy_markdown, !md.isEmpty else { return }
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(md, forType: .string)
        showTemporaryToast("已复制完整知识内容到剪贴板")
    }

    func copyTaskRequest(_ request: String) {
        let board = NSPasteboard.general
        board.clearContents()
        board.setString(request, forType: .string)
        showTemporaryToast("已复制，可以粘贴给 Agent；任务尚未执行")
    }

    func copyText(_ text: String, toast: String) {
        let board = NSPasteboard.general
        board.clearContents()
        board.setString(text, forType: .string)
        showTemporaryToast(toast)
    }

    func openSourceFile(_ fullPath: String) {
        let fileURL = URL(fileURLWithPath: fullPath)
        if let vscodeURL = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.microsoft.VSCode") {
            let cfg = NSWorkspace.OpenConfiguration()
            NSWorkspace.shared.open([fileURL], withApplicationAt: vscodeURL, configuration: cfg, completionHandler: nil)
        } else {
            NSWorkspace.shared.open(fileURL)
        }
    }

    private func showTemporaryToast(_ text: String) {
        toastMessage = text
        DispatchQueue.main.asyncAfter(deadline: .now() + 3.2) { [weak self] in
            if self?.toastMessage == text {
                self?.toastMessage = ""
            }
        }
    }
}

// MARK: - Custom NooMesh Throne-Crown, Doctrine-Tome & Contract-Cog Vector Glyph

private struct NooMeshEmblemPaths {
    let solid: CGPath
    let tomeWithLines: CGPath
    let haloCutout: CGPath
    let star: CGPath

    static func build(size sz: CGSize) -> NooMeshEmblemPaths {
        let w = sz.width
        let h = sz.height
        let cx = w * 0.5
        let cy = h * 0.54

        let solid = CGMutablePath()

        // 1. Top Emperor's Golden Throne 3-Spire Crown
        let crownOriginY = cy - h * 0.03
        let rays: [(Double, CGFloat, CGFloat, CGFloat)] = [
            (-90.0, h * 0.16, h * 0.47, w * 0.084),
            (-54.0, h * 0.18, h * 0.38, w * 0.060),
            (-126.0, h * 0.18, h * 0.38, w * 0.060)
        ]
        for (deg, r1, r2, bw) in rays {
            let rad = deg * .pi / 180.0
            let perp = rad + .pi / 2.0
            let b = CGPoint(x: cx + CGFloat(cos(rad)) * r1, y: crownOriginY + CGFloat(sin(rad)) * r1)
            let tip = CGPoint(x: cx + CGFloat(cos(rad)) * r2, y: crownOriginY + CGFloat(sin(rad)) * r2)
            solid.move(to: CGPoint(x: b.x + CGFloat(cos(perp)) * bw * 0.5, y: b.y + CGFloat(sin(perp)) * bw * 0.5))
            solid.addLine(to: tip)
            solid.addLine(to: CGPoint(x: b.x - CGFloat(cos(perp)) * bw * 0.5, y: b.y - CGFloat(sin(perp)) * bw * 0.5))
            solid.closeSubpath()
        }

        // 2. Right Side — Machine-Executable Contract Half-Cog
        let rCenter = CGPoint(x: cx + w * 0.03, y: cy + h * 0.06)
        let cogOuter = min(w, h) * 0.43
        let cogRoot = cogOuter * 0.74
        let cogInner = cogOuter * 0.46
        solid.move(to: CGPoint(x: rCenter.x + w * 0.07, y: rCenter.y - cogRoot * 0.94))
        for deg in [-56.0, -18.0, 20.0, 58.0] {
            let a1 = (deg - 11.5) * .pi / 180.0
            let a2 = (deg - 8.5) * .pi / 180.0
            let a3 = (deg + 8.5) * .pi / 180.0
            let a4 = (deg + 11.5) * .pi / 180.0
            solid.addLine(to: CGPoint(x: rCenter.x + CGFloat(cos(a1)) * cogRoot, y: rCenter.y + CGFloat(sin(a1)) * cogRoot))
            solid.addLine(to: CGPoint(x: rCenter.x + CGFloat(cos(a2)) * cogOuter, y: rCenter.y + CGFloat(sin(a2)) * cogOuter))
            solid.addLine(to: CGPoint(x: rCenter.x + CGFloat(cos(a3)) * cogOuter, y: rCenter.y + CGFloat(sin(a3)) * cogOuter))
            solid.addLine(to: CGPoint(x: rCenter.x + CGFloat(cos(a4)) * cogRoot, y: rCenter.y + CGFloat(sin(a4)) * cogRoot))
        }
        solid.addLine(to: CGPoint(x: rCenter.x + w * 0.07, y: rCenter.y + cogRoot * 0.94))
        solid.addLine(to: CGPoint(x: rCenter.x + w * 0.07, y: rCenter.y + cogInner * 0.92))
        for deg in stride(from: 72.0, through: -72.0, by: -9.0) {
            let rad = deg * .pi / 180.0
            solid.addLine(to: CGPoint(x: rCenter.x + CGFloat(cos(rad)) * cogInner, y: rCenter.y + CGFloat(sin(rad)) * cogInner))
        }
        solid.closeSubpath()

        // 3. Central Spine — Golden Throne Pillar & Pedestal
        let spineW = max(1.5, w * 0.085)
        solid.addRoundedRect(
            in: CGRect(x: cx - spineW * 0.5, y: cy - h * 0.16, width: spineW, height: h * 0.52),
            cornerWidth: spineW * 0.4,
            cornerHeight: spineW * 0.4
        )
        solid.move(to: CGPoint(x: cx - w * 0.13, y: cy + h * 0.38))
        solid.addLine(to: CGPoint(x: cx + w * 0.13, y: cy + h * 0.38))
        solid.addLine(to: CGPoint(x: cx + w * 0.07, y: cy + h * 0.31))
        solid.addLine(to: CGPoint(x: cx - w * 0.07, y: cy + h * 0.31))
        solid.closeSubpath()

        // 4. Left Side — Open Illuminated Doctrine Tome Page with 2 Negative-Space Lines
        let tome = CGMutablePath()
        tome.move(to: CGPoint(x: cx - w * 0.11, y: cy - h * 0.14))
        tome.addQuadCurve(to: CGPoint(x: cx - w * 0.46, y: cy - h * 0.10), control: CGPoint(x: cx - w * 0.28, y: cy - h * 0.18))
        tome.addLine(to: CGPoint(x: cx - w * 0.42, y: cy + h * 0.25))
        tome.addQuadCurve(to: CGPoint(x: cx - w * 0.11, y: cy + h * 0.27), control: CGPoint(x: cx - w * 0.26, y: cy + h * 0.22))
        tome.closeSubpath()

        let lineH = max(1.0, h * 0.054)
        for ly in [cy - h * 0.01, cy + h * 0.10] {
            tome.addRoundedRect(
                in: CGRect(x: cx - w * 0.37, y: ly - lineH * 0.5, width: w * 0.20, height: lineH),
                cornerWidth: lineH * 0.5,
                cornerHeight: lineH * 0.5
            )
        }

        // 5. Central Halo Cutout & Unified Session Astral Spark
        let corePt = CGPoint(x: cx, y: cy + h * 0.06)
        let haloR = min(w, h) * 0.165
        let halo = CGMutablePath()
        halo.addEllipse(in: CGRect(x: corePt.x - haloR, y: corePt.y - haloR, width: haloR * 2.0, height: haloR * 2.0))

        let d = haloR * 0.82
        let k = d * 0.28
        let star = CGMutablePath()
        star.move(to: CGPoint(x: corePt.x, y: corePt.y - d))
        star.addQuadCurve(to: CGPoint(x: corePt.x + d, y: corePt.y), control: CGPoint(x: corePt.x + k, y: corePt.y - k))
        star.addQuadCurve(to: CGPoint(x: corePt.x, y: corePt.y + d), control: CGPoint(x: corePt.x + k, y: corePt.y + k))
        star.addQuadCurve(to: CGPoint(x: corePt.x - d, y: corePt.y), control: CGPoint(x: corePt.x - k, y: corePt.y + k))
        star.addQuadCurve(to: CGPoint(x: corePt.x, y: corePt.y - d), control: CGPoint(x: corePt.x - k, y: corePt.y - k))
        star.closeSubpath()

        return NooMeshEmblemPaths(solid: solid, tomeWithLines: tome, haloCutout: halo, star: star)
    }
}

struct NooMeshGlyphView: View {
    let size: CGFloat

    var body: some View {
        Canvas { ctx, sz in
            let parts = NooMeshEmblemPaths.build(size: sz)
            ctx.drawLayer { layer in
                layer.fill(Path(parts.solid), with: .foreground)
                layer.fill(Path(parts.tomeWithLines), with: .foreground, style: FillStyle(eoFill: true))
                layer.blendMode = .destinationOut
                layer.fill(Path(parts.haloCutout), with: .color(.black))
                layer.blendMode = .normal
                layer.fill(Path(parts.star), with: .foreground)
            }
        }
        .frame(width: size * 1.12, height: size)
    }
}

func makeNooMeshStatusBarImage(pointSize: CGFloat = 18.5) -> NSImage {
    let size = NSSize(width: round(pointSize * 1.12 * 2.0) / 2.0, height: pointSize)
    let image = NSImage(size: size, flipped: true) { rect in
        guard let cg = NSGraphicsContext.current?.cgContext else { return false }
        let parts = NooMeshEmblemPaths.build(size: rect.size)

        cg.beginTransparencyLayer(auxiliaryInfo: nil)
        cg.setFillColor(NSColor.black.cgColor)
        cg.addPath(parts.solid)
        cg.fillPath()

        cg.addPath(parts.tomeWithLines)
        cg.fillPath(using: .evenOdd)

        cg.setBlendMode(.destinationOut)
        cg.addPath(parts.haloCutout)
        cg.fillPath()

        cg.setBlendMode(.normal)
        cg.setFillColor(NSColor.black.cgColor)
        cg.addPath(parts.star)
        cg.fillPath()
        cg.endTransparencyLayer()
        return true
    }
    image.isTemplate = true
    image.accessibilityDescription = "NooMesh 本地知识状态"
    return image
}

// MARK: - Liquid Glass Optical Tokens & Modifiers

enum GlassPalette {
    static let primaryLabel = Color(nsColor: .labelColor)
    static let secondaryLabel = Color(nsColor: .secondaryLabelColor)
    static let tertiaryLabel = Color(nsColor: .tertiaryLabelColor)
    static let onlineDot = Color(nsColor: .systemGreen)
    static let standbyDot = Color(nsColor: .tertiaryLabelColor)

    static func bodyGradient(_ scheme: ColorScheme, emphasized: Bool = false) -> LinearGradient {
        if scheme == .dark {
            return LinearGradient(
                colors: [
                    Color.white.opacity(emphasized ? 0.16 : 0.105),
                    Color.white.opacity(emphasized ? 0.075 : 0.042)
                ],
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            )
        } else {
            return LinearGradient(
                colors: [
                    Color.white.opacity(emphasized ? 0.68 : 0.50),
                    Color.white.opacity(emphasized ? 0.42 : 0.26)
                ],
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            )
        }
    }

    static func specularRimGradient(_ scheme: ColorScheme, active: Bool = false) -> LinearGradient {
        if scheme == .dark {
            return LinearGradient(
                stops: [
                    .init(color: Color.white.opacity(active ? 0.42 : 0.26), location: 0.0),
                    .init(color: Color.white.opacity(0.04), location: 0.48),
                    .init(color: Color.white.opacity(active ? 0.22 : 0.12), location: 1.0)
                ],
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            )
        } else {
            return LinearGradient(
                stops: [
                    .init(color: Color.white.opacity(active ? 0.95 : 0.82), location: 0.0),
                    .init(color: Color.white.opacity(0.20), location: 0.48),
                    .init(color: Color.white.opacity(active ? 0.62 : 0.46), location: 1.0)
                ],
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            )
        }
    }

    static func recessedChannelFill(_ scheme: ColorScheme) -> Color {
        return scheme == .dark ? Color.black.opacity(0.26) : Color.black.opacity(0.055)
    }

    static func microCapsuleFill(_ scheme: ColorScheme) -> Color {
        return scheme == .dark ? Color.white.opacity(0.10) : Color.white.opacity(0.52)
    }
}

struct LiquidDropletModifier: ViewModifier {
    @Environment(\.colorScheme) private var colorScheme
    @State private var hoverLocation: CGPoint? = nil

    var cornerRadius: CGFloat = 15
    var emphasized: Bool = false
    var activeRim: Bool = false
    var interactiveHover: Bool = true

    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
        content
            .background(
                ZStack {
                    // 1. Translucent refractive droplet body
                    shape.fill(GlassPalette.bodyGradient(colorScheme, emphasized: emphasized))

                    // 2. Top-edge convex liquid meniscus sheen
                    LinearGradient(
                        stops: [
                            .init(color: Color.white.opacity(colorScheme == .dark ? 0.16 : 0.55), location: 0.0),
                            .init(color: Color.clear, location: 0.42)
                        ],
                        startPoint: .top,
                        endPoint: .bottom
                    )
                    .clipShape(shape)

                    // 3. Interactive cursor-tracking liquid caustic highlight
                    if let pt = hoverLocation {
                        RadialGradient(
                            colors: [
                                Color.white.opacity(colorScheme == .dark ? 0.16 : 0.44),
                                Color.clear
                            ],
                            center: .topLeading,
                            startRadius: 2,
                            endRadius: 120
                        )
                        .offset(x: pt.x - 16, y: pt.y - 16)
                        .clipShape(shape)
                    }
                }
                .shadow(
                    color: Color.black.opacity(colorScheme == .dark ? 0.24 : 0.065),
                    radius: emphasized ? 8 : 5,
                    x: 0,
                    y: emphasized ? 4 : 2
                )
            )
            .overlay(
                // 4. Diagonal dual-catchlight optical glass rim
                shape.strokeBorder(
                    GlassPalette.specularRimGradient(colorScheme, active: activeRim),
                    lineWidth: activeRim ? 1.0 : 0.8
                )
                .allowsHitTesting(false)
            )
            .onContinuousHover { phase in
                guard interactiveHover else { return }
                switch phase {
                case .active(let loc):
                    hoverLocation = loc
                case .ended:
                    hoverLocation = nil
                }
            }
    }
}

extension View {
    func liquidDroplet(
        cornerRadius: CGFloat = 15,
        emphasized: Bool = false,
        activeRim: Bool = false,
        interactiveHover: Bool = true
    ) -> some View {
        modifier(
            LiquidDropletModifier(
                cornerRadius: cornerRadius,
                emphasized: emphasized,
                activeRim: activeRim,
                interactiveHover: interactiveHover
            )
        )
    }
}

// MARK: - Liquid Glass Views

struct ServiceStatusItem: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    let symbol: String?
    let dotColor: Color?
    let label: String
    var symbolColor: Color? = nil
    var symbolGlow: Bool = false
    var isDropTargeted: Bool = false
    var showChevron: Bool = true
    var action: (() -> Void)? = nil

    private var pillContent: some View {
        let highlighted = isDropTargeted || (action != nil && isHovering)
        return HStack(spacing: 4) {
            if let dot = dotColor {
                Circle()
                    .fill(dot)
                    .frame(width: 6, height: 6)
                    .shadow(color: dot.opacity(0.55), radius: 3, x: 0, y: 0)
            }
            if let sym = symbol {
                Image(systemName: sym)
                    .font(.system(size: 9.5, weight: .medium))
                    .foregroundColor(
                        isDropTargeted
                            ? Color(nsColor: .controlAccentColor)
                            : (symbolColor ?? GlassPalette.secondaryLabel)
                    )
                    .shadow(
                        color: symbolGlow ? (symbolColor ?? GlassPalette.secondaryLabel).opacity(0.5) : .clear,
                        radius: 2.5, x: 0, y: 0
                    )
            }
            Text(label)
                .font(.system(size: 10.5, weight: highlighted ? .medium : .regular))
                .foregroundColor(highlighted ? GlassPalette.primaryLabel : GlassPalette.secondaryLabel)
                .lineLimit(1)
            if action != nil && showChevron {
                Image(systemName: "chevron.right")
                    .font(.system(size: 7.5, weight: .semibold))
                    .foregroundColor(highlighted ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
            }
        }
        .fixedSize(horizontal: true, vertical: false)
        .padding(.horizontal, 7.5)
        .padding(.vertical, 3.5)
        .background(
            Capsule()
                .fill(
                    isDropTargeted
                        ? Color(nsColor: .controlAccentColor).opacity(colorScheme == .dark ? 0.28 : 0.18)
                        : (action != nil && isHovering
                            ? (colorScheme == .dark ? Color.white.opacity(0.16) : Color.white.opacity(0.72))
                            : GlassPalette.microCapsuleFill(colorScheme))
                )
        )
        .overlay(
            Capsule()
                .strokeBorder(
                    isDropTargeted
                        ? AnyShapeStyle(Color(nsColor: .controlAccentColor).opacity(0.85))
                        : AnyShapeStyle(GlassPalette.specularRimGradient(colorScheme, active: action != nil && isHovering)),
                    lineWidth: isDropTargeted ? 1.15 : 0.65
                )
        )
        .scaleEffect(isDropTargeted ? 1.03 : 1.0)
        .animation(.easeOut(duration: 0.14), value: isDropTargeted)
    }

    var body: some View {
        if let action = action {
            Button(action: action) {
                pillContent
            }
            .buttonStyle(.plain)
            .onHover { isHovering = $0 }
        } else {
            pillContent
        }
    }
}

struct TokenGasGaugeCard: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    let gauge: GasGaugeSnapshot
    var compact: Bool = false
    let action: () -> Void

    private var clampedFill: CGFloat {
        CGFloat(min(1.0, max(0.0, gauge.fill_ratio)))
    }

    private func arcDial(size: CGFloat, lineWidth: CGFloat, iconSize: CGFloat) -> some View {
        ZStack {
            Circle()
                .trim(from: 0.16, to: 0.84)
                .stroke(
                    GlassPalette.recessedChannelFill(colorScheme),
                    style: StrokeStyle(lineWidth: lineWidth, lineCap: .round)
                )
                .rotationEffect(.degrees(90))

            Circle()
                .trim(from: 0.16, to: 0.16 + 0.68 * clampedFill)
                .stroke(
                    LinearGradient(
                        colors: colorScheme == .dark
                            ? [Color.white.opacity(0.55), Color.white]
                            : [Color.black.opacity(0.45), Color.black.opacity(0.88)],
                        startPoint: .leading,
                        endPoint: .trailing
                    ),
                    style: StrokeStyle(lineWidth: lineWidth, lineCap: .round)
                )
                .rotationEffect(.degrees(90))
                .animation(.spring(response: 0.5, dampingFraction: 0.8), value: clampedFill)

            VStack(spacing: 0.5) {
                Image(systemName: "gauge.with.dots.needle.67percent")
                    .font(.system(size: iconSize, weight: .semibold))
                    .foregroundColor(GlassPalette.primaryLabel)
                Text(String(format: "%.1f×", gauge.roi_multiple))
                    .font(.system(size: compact ? 8.0 : 8.5, weight: .semibold, design: .rounded).monospacedDigit())
                    .foregroundColor(GlassPalette.secondaryLabel)
            }
        }
        .frame(width: size, height: size)
    }

    var body: some View {
        Button(action: action) {
            Group {
                if compact {
                    VStack(alignment: .leading, spacing: 6.5) {
                        HStack(spacing: 4) {
                            Text("节省 Token 表盘")
                                .font(.system(size: 10, weight: .medium))
                                .foregroundColor(GlassPalette.secondaryLabel)
                                .lineLimit(1)
                            Spacer(minLength: 2)
                            Text("目标 \(gauge.next_milestone_formatted)")
                                .font(.system(size: 9, design: .monospaced))
                                .foregroundColor(GlassPalette.tertiaryLabel)
                                .lineLimit(1)
                                .minimumScaleFactor(0.85)
                            Image(systemName: "chevron.right")
                                .font(.system(size: 8, weight: .semibold))
                                .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
                        }

                        HStack(spacing: 9.5) {
                            arcDial(size: 42, lineWidth: 5.0, iconSize: 12.5)
                            VStack(alignment: .leading, spacing: 2) {
                                Text("~\(gauge.total_saved_formatted)")
                                    .font(.system(size: 19, weight: .bold, design: .rounded).monospacedDigit())
                                    .foregroundColor(GlassPalette.primaryLabel)
                                    .lineLimit(1)
                                    .minimumScaleFactor(0.75)
                                Text(String(format: "累计净省 · 回报 %.1f×", gauge.roi_multiple))
                                    .font(.system(size: 10, weight: .medium))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                    .lineLimit(1)
                                    .minimumScaleFactor(0.85)
                            }
                            Spacer(minLength: 0)
                        }

                        HStack(spacing: 4.5) {
                            gaugeMicroPill("24h +\(gauge.today_saved_formatted)")
                            gaugeMicroPill("投入 ~\(gauge.reused_acquisition_formatted)")
                            Spacer(minLength: 0)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 10.5)
                    .padding(.vertical, 9.5)
                } else {
                    HStack(spacing: 12) {
                        arcDial(size: 48, lineWidth: 5.5, iconSize: 13.5)

                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 5) {
                                Text("经验复用节省 Token 表盘")
                                    .font(.system(size: 10.5, weight: .medium))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                Spacer()
                                Text("目标 \(gauge.next_milestone_formatted)")
                                    .font(.system(size: 9.5, design: .monospaced))
                                    .foregroundColor(GlassPalette.tertiaryLabel)
                                Image(systemName: "chevron.right")
                                    .font(.system(size: 8.5, weight: .semibold))
                                    .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
                            }

                            HStack(alignment: .firstTextBaseline, spacing: 6) {
                                Text("~\(gauge.total_saved_formatted)")
                                    .font(.system(size: 20, weight: .bold, design: .rounded).monospacedDigit())
                                    .foregroundColor(GlassPalette.primaryLabel)
                                Text("Tokens 累计净省")
                                    .font(.system(size: 10.5, weight: .medium))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                Spacer()
                            }

                            HStack(spacing: 5.5) {
                                gaugeMicroPill("24h 省 +\(gauge.today_saved_formatted)")
                                gaugeMicroPill("获取投入 ~\(gauge.reused_acquisition_formatted)")
                                gaugeMicroPill(String(format: "回报 %.1f×", gauge.roi_multiple))
                            }
                        }
                    }
                    .padding(.horizontal, 11.5)
                    .padding(.vertical, 9.5)
                }
            }
            .liquidDroplet(cornerRadius: 16, emphasized: isHovering, activeRim: true)
            .scaleEffect(isHovering ? 1.012 : 1.0)
            .animation(.easeOut(duration: 0.14), value: isHovering)
            .contentShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
        }
        .buttonStyle(.plain)
        .onHover { hovering in
            isHovering = hovering
        }
        .help("点击查看 Token 节省账本与近 24 小时逐条命中明细")
    }

    private func gaugeMicroPill(_ text: String) -> some View {
        Text(text)
            .font(.system(size: compact ? 9.2 : 9.5, weight: .medium, design: .rounded).monospacedDigit())
            .foregroundColor(GlassPalette.secondaryLabel)
            .lineLimit(1)
            .minimumScaleFactor(0.85)
            .padding(.horizontal, compact ? 5.5 : 6.5)
            .padding(.vertical, 1.5)
            .background(
                Capsule()
                    .fill(GlassPalette.microCapsuleFill(colorScheme))
            )
            .overlay(
                Capsule()
                    .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.5)
            )
    }
}

struct TimeGasGaugeCard: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    let gauge: TimeGaugeSnapshot
    var compact: Bool = false
    let action: () -> Void

    private var clampedFill: CGFloat {
        CGFloat(min(1.0, max(0.0, gauge.fill_ratio)))
    }

    private var heroValueText: String {
        if gauge.compared == 0 {
            return "0秒"
        }
        return gauge.total_net_ms >= 0 ? "~\(gauge.total_net_formatted)" : gauge.total_net_formatted
    }

    private var heroSubtitleText: String {
        if gauge.compared == 0 {
            return compact ? "待命中结算" : "排查耗时待命中结算"
        }
        if compact {
            let prefix = gauge.total_net_ms >= 0 ? "累计净省" : "对比差额"
            return "\(prefix) · \(gauge.compared)次"
        }
        return gauge.total_net_ms >= 0 ? "排查耗时累计净省" : "排查耗时对比差额"
    }

    private var todayPillText: String {
        if gauge.today_net_ms > 0 {
            return compact ? "24h +\(gauge.today_net_formatted)" : "24h 省 +\(gauge.today_net_formatted)"
        }
        if gauge.today_net_ms < 0 {
            return "24h \(gauge.today_net_formatted)"
        }
        return "24h 0秒"
    }

    private func arcDial(size: CGFloat, lineWidth: CGFloat, iconSize: CGFloat) -> some View {
        ZStack {
            Circle()
                .trim(from: 0.16, to: 0.84)
                .stroke(
                    GlassPalette.recessedChannelFill(colorScheme),
                    style: StrokeStyle(lineWidth: lineWidth, lineCap: .round)
                )
                .rotationEffect(.degrees(90))

            Circle()
                .trim(from: 0.16, to: 0.16 + 0.68 * clampedFill)
                .stroke(
                    LinearGradient(
                        colors: colorScheme == .dark
                            ? [Color.white.opacity(0.55), Color.white]
                            : [Color.black.opacity(0.45), Color.black.opacity(0.88)],
                        startPoint: .leading,
                        endPoint: .trailing
                    ),
                    style: StrokeStyle(lineWidth: lineWidth, lineCap: .round)
                )
                .rotationEffect(.degrees(90))
                .animation(.spring(response: 0.5, dampingFraction: 0.8), value: clampedFill)

            VStack(spacing: 0.5) {
                Image(systemName: "stopwatch")
                    .font(.system(size: iconSize, weight: .semibold))
                    .foregroundColor(GlassPalette.primaryLabel)
                Text(String(format: "%.1f×", gauge.speedup_multiple))
                    .font(.system(size: compact ? 8.0 : 8.5, weight: .semibold, design: .rounded).monospacedDigit())
                    .foregroundColor(GlassPalette.secondaryLabel)
            }
        }
        .frame(width: size, height: size)
    }

    var body: some View {
        Button(action: action) {
            Group {
                if compact {
                    VStack(alignment: .leading, spacing: 6.5) {
                        HStack(spacing: 4) {
                            Text("节省排查时间表盘")
                                .font(.system(size: 10, weight: .medium))
                                .foregroundColor(GlassPalette.secondaryLabel)
                                .lineLimit(1)
                            Spacer(minLength: 2)
                            Text("目标 \(gauge.next_milestone_formatted)")
                                .font(.system(size: 9, design: .monospaced))
                                .foregroundColor(GlassPalette.tertiaryLabel)
                                .lineLimit(1)
                                .minimumScaleFactor(0.85)
                            Image(systemName: "chevron.right")
                                .font(.system(size: 8, weight: .semibold))
                                .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
                        }

                        HStack(spacing: 9.5) {
                            arcDial(size: 42, lineWidth: 5.0, iconSize: 12.0)
                            VStack(alignment: .leading, spacing: 2) {
                                Text(heroValueText)
                                    .font(.system(size: 19, weight: .bold, design: .rounded).monospacedDigit())
                                    .foregroundColor(GlassPalette.primaryLabel)
                                    .lineLimit(1)
                                    .minimumScaleFactor(0.75)
                                Text(heroSubtitleText)
                                    .font(.system(size: 10, weight: .medium))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                    .lineLimit(1)
                                    .minimumScaleFactor(0.85)
                            }
                            Spacer(minLength: 0)
                        }

                        HStack(spacing: 4.5) {
                            gaugeMicroPill(todayPillText)
                            gaugeMicroPill("原需 ~\(gauge.total_baseline_formatted)")
                            Spacer(minLength: 0)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 10.5)
                    .padding(.vertical, 9.5)
                } else {
                    HStack(spacing: 12) {
                        arcDial(size: 48, lineWidth: 5.5, iconSize: 13)

                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 5) {
                                Text("经验复用节省排查时间表盘")
                                    .font(.system(size: 10.5, weight: .medium))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                Spacer()
                                Text("目标 \(gauge.next_milestone_formatted)")
                                    .font(.system(size: 9.5, design: .monospaced))
                                    .foregroundColor(GlassPalette.tertiaryLabel)
                                Image(systemName: "chevron.right")
                                    .font(.system(size: 8.5, weight: .semibold))
                                    .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
                            }

                            HStack(alignment: .firstTextBaseline, spacing: 6) {
                                Text(heroValueText)
                                    .font(.system(size: 20, weight: .bold, design: .rounded).monospacedDigit())
                                    .foregroundColor(GlassPalette.primaryLabel)
                                Text(heroSubtitleText)
                                    .font(.system(size: 10.5, weight: .medium))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                Spacer()
                            }

                            HStack(spacing: 5.5) {
                                gaugeMicroPill(todayPillText)
                                gaugeMicroPill("原需 ~\(gauge.total_baseline_formatted)")
                                gaugeMicroPill(String(format: "提速 %.1f× · %d次", gauge.speedup_multiple, gauge.compared))
                            }
                        }
                    }
                    .padding(.horizontal, 11.5)
                    .padding(.vertical, 9.5)
                }
            }
            .liquidDroplet(cornerRadius: 16, emphasized: isHovering, activeRim: true)
            .scaleEffect(isHovering ? 1.012 : 1.0)
            .animation(.easeOut(duration: 0.14), value: isHovering)
            .contentShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
        }
        .buttonStyle(.plain)
        .onHover { hovering in
            isHovering = hovering
        }
        .help("点击查看排查时间节省账本与逐会话首次 vs 复用对比明细")
    }

    private func gaugeMicroPill(_ text: String) -> some View {
        Text(text)
            .font(.system(size: compact ? 9.2 : 9.5, weight: .medium, design: .rounded).monospacedDigit())
            .foregroundColor(GlassPalette.secondaryLabel)
            .lineLimit(1)
            .minimumScaleFactor(0.85)
            .padding(.horizontal, compact ? 5.5 : 6.5)
            .padding(.vertical, 1.5)
            .background(
                Capsule()
                    .fill(GlassPalette.microCapsuleFill(colorScheme))
            )
            .overlay(
                Capsule()
                    .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.5)
            )
    }
}

struct FrequentKnowledgeButton: View {
    @State private var isHovering = false
    let item: FrequentKnowledgeItem
    let action: () -> Void

    private var cardContent: some View {
        HStack(spacing: 6) {
            Image(systemName: item.kind == .solution ? "gearshape" : "book")
                .foregroundColor(GlassPalette.secondaryLabel)
                .accessibilityHidden(true)
            Text(item.title)
                .font(.system(size: 12, weight: .semibold))
                .foregroundColor(GlassPalette.primaryLabel)
                .multilineTextAlignment(.leading)
                .lineLimit(2)
            Spacer(minLength: 2)
            Text("\(item.sessions_count) 个会话")
                .font(.caption2)
                .foregroundColor(GlassPalette.secondaryLabel)
                .fixedSize()
            Image(systemName: "chevron.right").font(.caption2).accessibilityHidden(true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 10)
        .padding(.vertical, 8.5)
        .liquidDroplet(
            cornerRadius: 14,
            emphasized: isHovering,
            activeRim: isHovering
        )
        .scaleEffect(isHovering ? 1.02 : 1.0)
        .animation(.easeOut(duration: 0.14), value: isHovering)
        .contentShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    var body: some View {
        Button(action: action) {
            cardContent
        }
        .buttonStyle(.plain)
        .onHover { isHovering = $0 }
        .help("\(item.title) · \(item.workspace)\n近 30 天有 \(item.sessions_count) 个不同会话主动调用")
        .accessibilityLabel("\(item.title)，\(item.sessions_count) 个会话调用")
        .accessibilityHint("查看详情，不会执行")
    }
}

struct LiquidSegmentedBar: View {
    @Environment(\.colorScheme) private var colorScheme
    @Namespace private var tabNamespace
    @Binding var selection: Int
    let leftTitle: String
    let rightTitle: String

    var body: some View {
        HStack(spacing: 4) {
            segmentButton(index: 0, title: leftTitle)
            segmentButton(index: 1, title: rightTitle)
        }
        .padding(3.5)
        .background(
            Capsule()
                .fill(GlassPalette.recessedChannelFill(colorScheme))
        )
        .overlay(
            Capsule()
                .strokeBorder(
                    Color.white.opacity(colorScheme == .dark ? 0.10 : 0.42),
                    lineWidth: 0.6
                )
        )
    }

    private func segmentButton(index: Int, title: String) -> some View {
        let isSelected = selection == index
        return Button(action: {
            withAnimation(.spring(response: 0.34, dampingFraction: 0.76)) {
                selection = index
            }
        }) {
            Text(title)
                .font(.system(size: 11.5, weight: isSelected ? .semibold : .regular))
                .foregroundColor(isSelected ? GlassPalette.primaryLabel : GlassPalette.secondaryLabel)
                .frame(maxWidth: .infinity)
                .padding(.vertical, 5.5)
                .background(
                    ZStack {
                        if isSelected {
                            Capsule()
                                .fill(
                                    LinearGradient(
                                        colors: colorScheme == .dark
                                            ? [Color.white.opacity(0.22), Color.white.opacity(0.11)]
                                            : [Color.white.opacity(0.88), Color.white.opacity(0.62)],
                                        startPoint: .top,
                                        endPoint: .bottom
                                    )
                                )
                                .overlay(
                                    Capsule()
                                        .strokeBorder(
                                            GlassPalette.specularRimGradient(colorScheme, active: true),
                                            lineWidth: 0.85
                                        )
                                )
                                .shadow(
                                    color: Color.black.opacity(colorScheme == .dark ? 0.28 : 0.08),
                                    radius: 4, x: 0, y: 1.5
                                )
                                .matchedGeometryEffect(id: "activeLiquidPill", in: tabNamespace)
                        }
                    }
                )
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
    }
}

struct KnowledgeKindInfo: Identifiable, Equatable {
    struct DetailRow: Identifiable, Equatable {
        let id: String
        let title: String
        let body: String
    }

    let id: String
    let symbol: String
    let label: String
    let subtitle: String
    let summary: String
    let details: [DetailRow]
    let priorityNote: String

    static let orderedKinds: [String] = ["memo", "claim", "solution", "candidate", "legacy"]

    static func normalizedKind(_ rawKind: String) -> String {
        switch rawKind {
        case "memo", "solution", "candidate", "legacy":
            return rawKind
        default:
            return "claim"
        }
    }

    static func from(_ rawKind: String) -> KnowledgeKindInfo {
        switch normalizedKind(rawKind) {
        case "memo":
            return KnowledgeKindInfo(
                id: "memo",
                symbol: "book",
                label: "经验",
                subtitle: "Rule / Trap Memo · llr.memo.v1",
                summary: "记录架构边界、踩坑原因与可操作结论的规则备忘录，召回后作为护栏注入给 Agent 阅读遵循。",
                details: [
                    DetailRow(id: "structure", title: "核心结构", body: "When（触发场景）+ Rule（应遵循规则）+ Trap（常见误区）。"),
                    DetailRow(id: "verify", title: "验证方式", body: "绑定源码路径、SHA-256 指纹与关键符号；源码变动时自动提醒漂移或熔断。"),
                    DetailRow(id: "usage", title: "适用场景", body: "初始化顺序、隐含约束、避坑教训等需要模型理解并遵守的工程经验。"),
                ],
                priorityNote: "已验证知识 · 与实证同级召回"
            )
        case "solution":
            return KnowledgeKindInfo(
                id: "solution",
                symbol: "gearshape",
                label: "机器任务",
                subtitle: "零模型 P/R/Q 契约 · llr.solution.v1",
                summary: "将可重复的确定性检查或受控流程编译成机器直接执行的程序化契约，命中后本地运行，无需调用大模型。",
                details: [
                    DetailRow(id: "structure", title: "核心结构", body: "P 前置条件（文件指纹 / 枚举参数）→ R 有界步骤 → Q 后置校验与边界。"),
                    DetailRow(id: "verify", title: "验证方式", body: "仅允许白名单只读检查或已授权校验器执行，禁止任意脚本与越界操作。"),
                    DetailRow(id: "usage", title: "适用场景", body: "配置基线核对、高频重复诊断等可完全程序化的确定性任务（0 模型调用）。"),
                ],
                priorityNote: "已验证知识 · 召回优先级最高"
            )
        case "candidate":
            return KnowledgeKindInfo(
                id: "candidate",
                symbol: "questionmark.circle",
                label: "待验证",
                subtitle: "Unverified Candidate",
                summary: "从会话排查或检索回执中捕获的候选线索，尚未完成源码符号锚点或确定性断言验证。",
                details: [
                    DetailRow(id: "status", title: "当前状态", body: "仅作只读线索展示，不会自动晋升为正式经验，也不计入 Token 节省账本。"),
                    DetailRow(id: "next", title: "如何转正", body: "补齐源码锚点或通过本地校验器验证后，发布为「经验」或「实证」。"),
                ],
                priorityNote: "未验证线索 · 仅供对照参考"
            )
        case "legacy":
            return KnowledgeKindInfo(
                id: "legacy",
                symbol: "clock.arrow.circlepath",
                label: "历史经验",
                subtitle: "Unverified Legacy Intake",
                summary: "从外部历史知识图谱导入的存档记录，仅保留历史来源说明，导入行为本身不授予验证背书。",
                details: [
                    DetailRow(id: "status", title: "当前状态", body: "召回优先级低于已验证条目，不计入 Token 节省统计。"),
                    DetailRow(id: "next", title: "使用提醒", body: "复用前请对照当前分支源码重新核实，或沉淀为新的「经验 / 实证」。"),
                ],
                priorityNote: "未验证存档 · 复用前需核实"
            )
        default:
            return KnowledgeKindInfo(
                id: "claim",
                symbol: "checkmark.seal",
                label: "实证",
                subtitle: "Evidence-Backed Claim",
                summary: "在明确条件范围内，针对不可变证据通过本地确定性断言（如 JSON / UI 校验）验证通过的客观事实基线。",
                details: [
                    DetailRow(id: "structure", title: "核心结构", body: "源码锚点 + 严格适用条件（Conditions）+ 不可变证据与断言结果。"),
                    DetailRow(id: "verify", title: "验证方式", body: "必须由注册的确定性谓词机械校验通过才能发布，不能仅靠纯文字总结。"),
                    DetailRow(id: "usage", title: "适用场景", body: "配置文件基线、接口事实、已验证环境状态，避免后续会话重复翻查源码。"),
                ],
                priorityNote: "已验证知识 · 客观事实基线"
            )
        }
    }
}

private struct ShowKindDefinitionActionKey: EnvironmentKey {
    static let defaultValue: (String) -> Void = { _ in }
}

extension EnvironmentValues {
    var showKindDefinition: (String) -> Void {
        get { self[ShowKindDefinitionActionKey.self] }
        set { self[ShowKindDefinitionActionKey.self] = newValue }
    }
}

struct KindDefinitionOverlayView: View {
    @Environment(\.colorScheme) private var colorScheme
    let info: KnowledgeKindInfo
    let onSelectKind: (String) -> Void
    let onDismiss: () -> Void

    var body: some View {
        ZStack {
            Color.black.opacity(colorScheme == .dark ? 0.42 : 0.18)
                .ignoresSafeArea()
                .onTapGesture { onDismiss() }

            VStack(alignment: .leading, spacing: 11) {
                HStack(alignment: .top, spacing: 9) {
                    ZStack {
                        Circle()
                            .fill(GlassPalette.microCapsuleFill(colorScheme))
                            .frame(width: 30, height: 30)
                            .overlay(
                                Circle()
                                    .strokeBorder(
                                        GlassPalette.specularRimGradient(colorScheme, active: true),
                                        lineWidth: 0.7
                                    )
                            )
                        Image(systemName: info.symbol)
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundColor(GlassPalette.primaryLabel)
                    }

                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 6) {
                            Text(info.label)
                                .font(.system(size: 14, weight: .semibold))
                                .foregroundColor(GlassPalette.primaryLabel)
                            Text(info.priorityNote)
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundColor(GlassPalette.secondaryLabel)
                                .padding(.horizontal, 6.5)
                                .padding(.vertical, 2)
                                .background(
                                    Capsule()
                                        .fill(GlassPalette.recessedChannelFill(colorScheme))
                                )
                        }
                        Text(info.subtitle)
                            .font(.system(size: 10, design: .monospaced))
                            .foregroundColor(GlassPalette.tertiaryLabel)
                    }

                    Spacer(minLength: 4)

                    Button(action: onDismiss) {
                        Image(systemName: "xmark")
                            .font(.system(size: 10, weight: .semibold))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .frame(width: 22, height: 22)
                            .background(
                                Circle()
                                    .fill(GlassPalette.microCapsuleFill(colorScheme))
                            )
                            .overlay(
                                Circle()
                                    .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.55)
                            )
                    }
                    .buttonStyle(.plain)
                    .help("关闭定义说明 (Esc)")
                }

                Text(info.summary)
                    .font(.system(size: 11.5))
                    .foregroundColor(GlassPalette.primaryLabel)
                    .fixedSize(horizontal: false, vertical: true)
                    .lineSpacing(2)

                VStack(alignment: .leading, spacing: 7) {
                    ForEach(info.details) { row in
                        VStack(alignment: .leading, spacing: 2) {
                            Text(row.title)
                                .font(.system(size: 10, weight: .semibold))
                                .foregroundColor(GlassPalette.secondaryLabel)
                            Text(row.body)
                                .font(.system(size: 11))
                                .foregroundColor(GlassPalette.primaryLabel)
                                .fixedSize(horizontal: false, vertical: true)
                                .lineSpacing(1.5)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
                .padding(10)
                .background(
                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                        .fill(GlassPalette.recessedChannelFill(colorScheme))
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                        .strokeBorder(
                            Color.white.opacity(colorScheme == .dark ? 0.10 : 0.40),
                            lineWidth: 0.55
                        )
                )

                VStack(alignment: .leading, spacing: 5) {
                    Text("点击切换对比其他标签")
                        .font(.system(size: 9.5, weight: .medium))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                    HStack(spacing: 5) {
                        ForEach(KnowledgeKindInfo.orderedKinds, id: \.self) { kindId in
                            let candidate = KnowledgeKindInfo.from(kindId)
                            let isSelected = candidate.id == info.id
                            Button(action: { onSelectKind(kindId) }) {
                                HStack(spacing: 3) {
                                    Image(systemName: candidate.symbol)
                                        .font(.system(size: 8.5, weight: .medium))
                                    Text(candidate.label)
                                        .font(.system(size: 10, weight: isSelected ? .semibold : .medium))
                                        .fixedSize()
                                }
                                .foregroundColor(isSelected ? GlassPalette.primaryLabel : GlassPalette.secondaryLabel)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 3.5)
                                .background(
                                    Capsule()
                                        .fill(
                                            isSelected
                                                ? (colorScheme == .dark ? Color.white.opacity(0.22) : Color.white.opacity(0.92))
                                                : GlassPalette.microCapsuleFill(colorScheme)
                                        )
                                )
                                .overlay(
                                    Capsule()
                                        .strokeBorder(
                                            GlassPalette.specularRimGradient(colorScheme, active: isSelected),
                                            lineWidth: isSelected ? 0.9 : 0.55
                                        )
                                )
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
            }
            .padding(14)
            .background(
                ZStack {
                    RoundedRectangle(cornerRadius: 18, style: .continuous)
                        .fill(.regularMaterial)
                    RoundedRectangle(cornerRadius: 18, style: .continuous)
                        .fill(GlassPalette.bodyGradient(colorScheme, emphasized: true))
                }
            )
            .overlay(
                RoundedRectangle(cornerRadius: 18, style: .continuous)
                    .strokeBorder(GlassPalette.specularRimGradient(colorScheme, active: true), lineWidth: 0.9)
            )
            .shadow(
                color: Color.black.opacity(colorScheme == .dark ? 0.45 : 0.18),
                radius: 18, x: 0, y: 8
            )
            .padding(.horizontal, 16)
            .transition(.opacity.combined(with: .scale(scale: 0.96)))
        }
    }
}

struct KnowledgeKindTag: View {
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.showKindDefinition) private var showKindDefinition
    @State private var isHovering = false
    let kind: String

    private var info: KnowledgeKindInfo {
        KnowledgeKindInfo.from(kind)
    }

    var body: some View {
        Button(action: {
            showKindDefinition(kind)
        }) {
            HStack(spacing: 3) {
                Image(systemName: info.symbol)
                    .font(.system(size: 8.5, weight: .medium))
                Text(info.label)
                    .font(.system(size: 9.5, weight: .medium))
            }
            .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.secondaryLabel)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(
                Capsule()
                    .fill(
                        isHovering
                            ? (colorScheme == .dark ? Color.white.opacity(0.20) : Color.white.opacity(0.88))
                            : GlassPalette.microCapsuleFill(colorScheme)
                    )
            )
            .overlay(
                Capsule()
                    .strokeBorder(
                        GlassPalette.specularRimGradient(colorScheme, active: isHovering),
                        lineWidth: isHovering ? 0.85 : 0.55
                    )
                    .allowsHitTesting(false)
            )
            .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .onHover { hovering in
            isHovering = hovering
        }
        .help("点击查看「\(info.label)」定义")
        .accessibilityLabel("\(info.label) 标签")
        .accessibilityHint("点击查看「\(info.label)」的具体定义")
    }
}

struct SessionKnowledgeRowButton: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    let item: SessionKnowledgeItem
    let fallbackWorkspace: String
    let onSelect: (String, String, String?, String) -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 5.5) {
            KnowledgeKindTag(kind: item.kind)
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 2) {
                Text(item.title)
                    .font(.system(size: 11))
                    .foregroundColor(GlassPalette.primaryLabel)
                    .lineLimit(2)
                    .multilineTextAlignment(.leading)
                    .fixedSize(horizontal: false, vertical: true)
                if let source = item.source {
                    Text(source)
                        .font(.system(size: 9.5))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                }
            }
            Spacer(minLength: 4)
            HStack(spacing: 4.5) {
                if let saved = item.saved_formatted {
                    Text("省 ~\(saved)")
                        .font(.system(size: 9.5, weight: .medium, design: .rounded).monospacedDigit())
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .padding(.horizontal, 5.5)
                        .padding(.vertical, 1.5)
                        .background(
                            Capsule()
                                .fill(GlassPalette.microCapsuleFill(colorScheme))
                        )
                }
                Text(item.time_ago)
                    .font(.system(size: 10))
                    .foregroundColor(GlassPalette.tertiaryLabel)
                Image(systemName: "chevron.right")
                    .font(.system(size: 8.5, weight: .semibold))
                    .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
            }
            .padding(.top, 1)
        }
        .padding(.horizontal, 6)
        .padding(.vertical, 3.5)
        .background(
            RoundedRectangle(cornerRadius: 7.5, style: .continuous)
                .fill(
                    isHovering
                        ? (colorScheme == .dark ? Color.white.opacity(0.11) : Color.white.opacity(0.62))
                        : Color.clear
                )
        )
        .contentShape(RoundedRectangle(cornerRadius: 7.5, style: .continuous))
        .onTapGesture {
            let ws = (item.workspace?.isEmpty == false) ? item.workspace : fallbackWorkspace
            onSelect(item.kind, item.subject, ws, item.title)
        }
        .accessibilityAddTraits(.isButton)
        .onHover { hovering in
            isHovering = hovering
        }
        .help("点击查看该条本地知识的完整内容")
    }
}

struct SessionCardView: View {
    @Environment(\.colorScheme) private var colorScheme
    let item: LiveSessionItem
    let onSelectKnowledge: (String, String, String?, String) -> Void

    var isRunning: Bool { item.state == "active" }

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 6) {
                HStack(spacing: 4.5) {
                    Circle()
                        .fill(isRunning ? GlassPalette.onlineDot : GlassPalette.standbyDot)
                        .frame(width: 6, height: 6)
                        .shadow(color: isRunning ? GlassPalette.onlineDot.opacity(0.6) : .clear, radius: 3)
                    Text(isRunning ? "执行中" : "待命")
                        .font(.system(size: 10.5, weight: isRunning ? .semibold : .medium))
                        .foregroundColor(isRunning ? GlassPalette.primaryLabel : GlassPalette.secondaryLabel)
                }

                Text("·")
                    .foregroundColor(GlassPalette.tertiaryLabel)

                Text("\(item.client) \(item.session_short)")
                    .font(.system(size: 10.5, weight: .regular, design: .monospaced))
                    .foregroundColor(GlassPalette.secondaryLabel)

                Text(item.display_workspace ?? item.workspace)
                    .font(.system(size: 10.5, weight: item.display_workspace == nil ? .regular : .medium))
                    .foregroundColor(item.display_workspace == nil ? GlassPalette.tertiaryLabel : GlassPalette.secondaryLabel)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help("启动目录或工作区 · \(item.workspace)")

                Spacer()

                Text(item.updated_ago)
                    .font(.system(size: 10))
                    .foregroundColor(GlassPalette.tertiaryLabel)
            }

            Text(item.title)
                .font(.system(size: 12, weight: .medium))
                .foregroundColor(GlassPalette.primaryLabel)
                .lineLimit(2)
                .fixedSize(horizontal: false, vertical: true)

            if let detail = item.association_detail, !detail.isEmpty {
                HStack(spacing: 4.5) {
                    Image(systemName: "link")
                        .font(.system(size: 9.5, weight: .semibold))
                    Text(detail)
                        .font(.system(size: 10.5, weight: .medium))
                        .lineLimit(1)
                }
                .foregroundColor(GlassPalette.secondaryLabel)
                .help(detail)
            }

            if !item.last_query.isEmpty {
                HStack(spacing: 4.5) {
                    Image(systemName: "magnifyingglass")
                        .font(.system(size: 9.5))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                    Text(item.last_query)
                        .font(.system(size: 10.5))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .lineLimit(1)
                }
            }

            if !item.knowledge_used.isEmpty {
                Rectangle()
                    .fill(Color.white.opacity(colorScheme == .dark ? 0.10 : 0.45))
                    .frame(height: 0.6)
                VStack(alignment: .leading, spacing: 2.5) {
                    HStack(spacing: 4.5) {
                        Image(systemName: "sparkles")
                            .font(.system(size: 9.5, weight: .medium))
                            .foregroundColor(GlassPalette.secondaryLabel)
                        Text("已命中历史经验 (\(item.knowledge_used.count))")
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundColor(GlassPalette.secondaryLabel)
                        Spacer()
                        if let sessSaved = item.saved_formatted, (item.saved_tokens ?? 0) > 0 {
                            Text("本会话共省 ~\(sessSaved) tok")
                                .font(.system(size: 9.5, weight: .semibold, design: .rounded).monospacedDigit())
                                .foregroundColor(GlassPalette.primaryLabel)
                        }
                    }
                    .padding(.bottom, 1.5)
                    ForEach(item.knowledge_used) { k in
                        SessionKnowledgeRowButton(
                            item: k,
                            fallbackWorkspace: item.workspace,
                            onSelect: onSelectKnowledge
                        )
                    }
                }
            } else {
                Text(item.association_detail == nil ? "本会话暂无历史经验命中记录" : "已关联工作区 · 暂未命中历史经验")
                    .font(.system(size: 10.5))
                    .foregroundColor(GlassPalette.tertiaryLabel)
            }
        }
        .padding(11.5)
        .liquidDroplet(cornerRadius: 16, emphasized: isRunning, activeRim: isRunning)
    }
}

struct ActivityRowView: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    let item: ActivityFeedItem
    let onSelect: (String, String, String?, String) -> Void

    var isLearned: Bool { item.event_type == "learned" }

    var body: some View {
        VStack(alignment: .leading, spacing: 5.5) {
            HStack(spacing: 5.5) {
                HStack(spacing: 3.5) {
                    Image(systemName: isLearned ? "checkmark.circle.fill" : "arrow.turn.down.right")
                        .font(.system(size: 9.5, weight: .medium))
                    Text(item.action)
                        .font(.system(size: 10.5, weight: .medium))
                }
                .foregroundColor(GlassPalette.secondaryLabel)

                KnowledgeKindTag(kind: item.kind)

                if let tokBadge = item.token_badge, !tokBadge.isEmpty {
                    Text(tokBadge)
                        .font(.system(size: 9.5, weight: .medium, design: .rounded).monospacedDigit())
                        .foregroundColor(GlassPalette.primaryLabel)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 1.5)
                        .background(
                            Capsule()
                                .fill(GlassPalette.microCapsuleFill(colorScheme))
                        )
                        .overlay(
                            Capsule()
                                .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.5)
                        )
                }

                Spacer()

                Text(item.time_ago)
                    .font(.system(size: 10))
                    .foregroundColor(GlassPalette.tertiaryLabel)

                Image(systemName: "chevron.right")
                    .font(.system(size: 9, weight: .semibold))
                    .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
            }

            Text(item.title)
                .font(.system(size: 12, weight: .medium))
                .foregroundColor(GlassPalette.primaryLabel)
                .lineLimit(2)
                .multilineTextAlignment(.leading)

            if !item.task_title.isEmpty {
                HStack(spacing: 4) {
                    Text(item.session_short)
                        .font(.system(size: 10, weight: .regular, design: .monospaced))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                    Text("·")
                        .foregroundColor(GlassPalette.tertiaryLabel)
                    Text(item.task_title)
                        .font(.system(size: 10.5))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .lineLimit(1)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(11)
        .liquidDroplet(cornerRadius: 15, emphasized: isHovering, activeRim: isHovering)
        .contentShape(RoundedRectangle(cornerRadius: 15, style: .continuous))
        .onTapGesture {
            onSelect(item.kind, item.subject, item.workspace, item.title)
        }
        .accessibilityAddTraits(.isButton)
        .onHover { hovering in
            isHovering = hovering
        }
        .help("点击查看完整知识经验")
    }
}

struct KnowledgeDetailView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var vm: DashboardViewModel

    private func integrityDotColor(_ status: String) -> Color {
        switch status {
        case "PASS", "EXACT":
            return GlassPalette.onlineDot
        case "SOFT_DRIFT":
            return Color(nsColor: .systemOrange)
        case "NEEDS_INPUT":
            return GlassPalette.tertiaryLabel
        default:
            return Color(nsColor: .systemRed)
        }
    }

    var body: some View {
        VStack(spacing: 10) {
            HStack(spacing: 8) {
                LiquidCapsuleButton(
                    title: vm.evidenceOrigin == nil ? vm.listScreen.backTitle : "返回这条经验",
                    systemImage: "chevron.left",
                    disabled: false,
                    action: { vm.closeKnowledgeDetail() }
                )

                Spacer()

                if vm.selectedDetail != nil {
                    LiquidCapsuleButton(
                        title: "复制全文",
                        systemImage: "doc.on.doc",
                        disabled: false,
                        action: { vm.copySelectedDetailMarkdown() }
                    )
                }
            }

            if let detail = vm.selectedDetail {
                ScrollView(.vertical, showsIndicators: false) {
                    VStack(alignment: .leading, spacing: 9) {
                        overviewCard(detail)
                        ForEach(detail.reading.guide) { sec in
                            sectionCard(sec)
                        }
                        if !detail.reading.steps.isEmpty {
                            DisclosureGroup("查看完整做法（\(detail.reading.steps.count) 步）") {
                                ForEach(Array(detail.reading.steps.enumerated()), id: \.offset) { i, step in
                                    Text("\(i + 1). \(step)")
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .font(.subheadline)
                                        .textSelection(.enabled)
                                }
                            }
                        }
                        if let request = detail.reading.ask {
                            sectionCard(KnowledgeDetailSection(label: "可以这样请 Agent 做", icon: "text.bubble",
                                                               body: request))
                            Button("复制请求给 Agent") { vm.copyTaskRequest(request) }
                                .help("只复制请求，不会发送或执行")
                        }
                        DisclosureGroup(detail.kind == "solution" ? "查看执行条件、步骤与校验" : "查看验证依据") {
                            VStack(alignment: .leading, spacing: 7) {
                                ForEach(detail.reading.supporting) { sec in sectionCard(sec) }
                                if !detail.anchors.isEmpty { anchorsCard(detail.anchors) }
                                if !detail.reading.related_claims.isEmpty {
                                    DisclosureGroup("同源实证 · \(detail.reading.related_claims.count) 条") {
                                        Text("来自同一版本的同一源码位置，供对照，不代表验证了本条规则。")
                                            .font(.caption)
                                            .foregroundColor(GlassPalette.secondaryLabel)
                                        ForEach(detail.reading.related_claims) { item in
                                            Button {
                                                vm.inspectRelatedEvidence(item)
                                            } label: {
                                                Label(item.title, systemImage: "doc.text.magnifyingglass")
                                                    .multilineTextAlignment(.leading)
                                            }
                                        }
                                    }
                                }
                            }
                            .padding(.top, 5)
                        }
                        DisclosureGroup("查看记录信息与使用统计") {
                            VStack(alignment: .leading, spacing: 7) {
                                Text("\(detail.workspace) · \(detail.id) · v\(detail.version)")
                                    .font(.caption).textSelection(.enabled)
                                if !detail.tags.isEmpty {
                                    Text(detail.tags.joined(separator: " · ")).font(.caption)
                                }
                                Text("累计调用 \(detail.usage.hit_count) 次 · 最近 \(detail.usage.last_hit_ago)")
                                    .font(.caption)
                                tokenLedgerCard(detail.tokens)
                                if let report = detail.investigation_time {
                                    Label("排查时间", systemImage: "clock").font(.caption)
                                    if !report.records.contains(where: \.isBaseline) {
                                        Text("首次耗时未知 · 没有可比的首次记录").font(.caption)
                                    }
                                    ForEach(report.records) { row in InvestigationRecordView(row: row) }
                                }
                            }
                            .padding(.top, 5)
                        }
                    }
                    .padding(.vertical, 2)
                }
                .id(vm.selectedRef?.cacheKey)
            } else if vm.isLoadingDetail {
                Spacer()
                ProgressView("正在读取完整知识经验…")
                    .font(.system(size: 12))
                Spacer()
            } else {
                Spacer()
                VStack(spacing: 8) {
                    Image(systemName: "exclamationmark.circle")
                        .font(.system(size: 24, weight: .light))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                    Text(vm.detailError ?? "未找到该条本地知识")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundColor(GlassPalette.secondaryLabel)
                }
                Spacer()
            }
        }
    }

    private func feedbackControls(_ detail: KnowledgeItemDetail, current: String) -> some View {
        let choices = [(key: "helpful", label: "有帮助"), (key: "not_applicable", label: "不适用"),
                       (key: "needs_correction", label: "需修正")]
        return VStack(alignment: .leading, spacing: 5) {
            Text("反馈仅存本机。「需修正」会暂停复用，保留原文。")
                .font(.caption).foregroundColor(GlassPalette.secondaryLabel)
            HStack(spacing: 7) {
                ForEach(choices, id: \.key) { option in
                    let selected = current == option.key
                    Button {
                        guard !selected else { return }
                        vm.openKnowledgeDetail(kind: "memo", subject: detail.id, workspace: detail.workspace,
                                               fallbackTitle: detail.title, feedback: (option.key, detail.version))
                    } label: {
                        HStack(spacing: 3) {
                            if selected { Image(systemName: "checkmark") }
                            Text(option.label)
                        }
                    }
                    .buttonStyle(.bordered)
                    .tint(selected ? Color.accentColor : Color.secondary)
                    .accessibilityAddTraits(selected ? .isSelected : [])
                }
            }
        }
    }

    private func overviewCard(_ detail: KnowledgeItemDetail) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(detail.reading.title)
                .font(.system(size: 14, weight: .semibold))
                .foregroundColor(GlassPalette.primaryLabel)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
            HStack(spacing: 6) {
                KnowledgeKindTag(kind: detail.kind)
                HStack(spacing: 4.5) {
                    Circle()
                        .fill(integrityDotColor(detail.integrity_status))
                        .frame(width: 6, height: 6)
                    Text(detail.integrity_label)
                        .font(.system(size: 10))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Text(detail.reading.note)
                .font(.caption)
                .foregroundColor(GlassPalette.secondaryLabel)
                .fixedSize(horizontal: false, vertical: true)
            if detail.kind == "memo", detail.lifecycle == "active",
               let feedback = detail.reading.feedback, !feedback.isEmpty {
                feedbackControls(detail, current: feedback)
            }
        }
        .padding(12)
        .liquidDroplet(cornerRadius: 16, emphasized: true, activeRim: true, interactiveHover: false)
    }

    private func tokenLedgerCard(_ tok: KnowledgeTokenSummary) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 5) {
                Image(systemName: "gauge.with.dots.needle.67percent")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundColor(GlassPalette.secondaryLabel)
                Text("Token 节省账本")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundColor(GlassPalette.secondaryLabel)
                Spacer()
                Text(tok.basis_label)
                    .font(.system(size: 9.5, weight: .medium))
                    .foregroundColor(GlassPalette.tertiaryLabel)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 1.5)
                    .background(
                        Capsule()
                            .fill(GlassPalette.recessedChannelFill(colorScheme))
                    )
            }

            HStack(spacing: 6) {
                ledgerCell(label: "首次获取耗", value: "~\(tok.acquisition_formatted)")
                ledgerCell(label: "单次注入", value: "\(tok.injected_tokens)")
                ledgerCell(label: "单次净省", value: "~\(tok.saved_per_hit_formatted)")
                ledgerCell(label: "累计已省", value: "~\(tok.cumulative_saved_formatted)")
            }
        }
        .padding(11)
        .liquidDroplet(cornerRadius: 15, interactiveHover: false)
    }

    private func ledgerCell(label: String, value: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(.system(size: 9.5))
                .foregroundColor(GlassPalette.tertiaryLabel)
                .lineLimit(1)
            Text(value)
                .font(.system(size: 13, weight: .semibold, design: .rounded).monospacedDigit())
                .foregroundColor(GlassPalette.primaryLabel)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 7.5)
        .padding(.vertical, 5.5)
        .background(
            RoundedRectangle(cornerRadius: 9, style: .continuous)
                .fill(GlassPalette.recessedChannelFill(colorScheme))
        )
    }

    private func sectionCard(_ sec: KnowledgeDetailSection) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 5) {
                Image(systemName: sec.icon)
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundColor(GlassPalette.secondaryLabel)
                Text(sec.label)
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundColor(GlassPalette.secondaryLabel)
                Spacer()
            }

            Text(sec.body)
                .font(.system(size: 11.5, weight: .regular))
                .lineSpacing(2.8)
                .foregroundColor(GlassPalette.primaryLabel)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
                .textSelection(.enabled)
        }
        .padding(11.5)
        .liquidDroplet(cornerRadius: 15, interactiveHover: false)
    }

    private func anchorsCard(_ anchors: [KnowledgeAnchorDetail]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 5) {
                Image(systemName: "link")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundColor(GlassPalette.secondaryLabel)
                Text("绑定源码与符号锚点 (\(anchors.count))")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundColor(GlassPalette.secondaryLabel)
                Spacer()
            }

            ForEach(Array(anchors.enumerated()), id: \.element.id) { index, anchor in
                if index > 0 {
                    Rectangle()
                        .fill(Color.white.opacity(colorScheme == .dark ? 0.10 : 0.45))
                        .frame(height: 0.6)
                }
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 6) {
                        Circle()
                            .fill(integrityDotColor(anchor.status))
                            .frame(width: 5.5, height: 5.5)
                        Text((anchor.path as NSString).lastPathComponent)
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundColor(GlassPalette.primaryLabel)
                            .lineLimit(1)
                        Text(anchor.status_label)
                            .font(.system(size: 9.5))
                            .foregroundColor(GlassPalette.tertiaryLabel)
                        Spacer()
                        if let fullPath = anchor.full_path {
                            Button(action: { vm.openSourceFile(fullPath) }) {
                                HStack(spacing: 3) {
                                    Image(systemName: "arrow.up.forward.app")
                                        .font(.system(size: 9, weight: .medium))
                                    Text("打开源码")
                                        .font(.system(size: 9.5, weight: .medium))
                                }
                                .foregroundColor(GlassPalette.primaryLabel)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2.5)
                                .background(
                                    Capsule()
                                        .fill(GlassPalette.microCapsuleFill(colorScheme))
                                )
                                .overlay(
                                    Capsule()
                                        .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.55)
                                )
                            }
                            .buttonStyle(.plain)
                        }
                    }

                    Text(anchor.path)
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)

                    if !anchor.symbols.isEmpty {
                        ScrollView(.horizontal, showsIndicators: false) {
                            HStack(spacing: 5) {
                                ForEach(anchor.symbols, id: \.self) { sym in
                                    HStack(spacing: 3) {
                                        Image(systemName: "curlybraces")
                                            .font(.system(size: 8))
                                        Text(sym)
                                            .font(.system(size: 9.5, design: .monospaced))
                                    }
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 2)
                                    .background(
                                        Capsule()
                                            .fill(GlassPalette.recessedChannelFill(colorScheme))
                                    )
                                }
                            }
                        }
                    }
                }
            }
        }
        .padding(11.5)
        .liquidDroplet(cornerRadius: 15, interactiveHover: false)
    }
}

struct LiquidCapsuleButton: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    let title: String
    let systemImage: String
    let disabled: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) {
                Image(systemName: systemImage)
                    .font(.system(size: 10.5, weight: .medium))
                Text(title)
                    .font(.system(size: 11, weight: .medium))
            }
            .foregroundColor(GlassPalette.primaryLabel)
            .padding(.horizontal, 11.5)
            .padding(.vertical, 6)
            .background(
                Capsule()
                    .fill(GlassPalette.bodyGradient(colorScheme, emphasized: isHovering))
                    .shadow(
                        color: Color.black.opacity(colorScheme == .dark ? 0.24 : 0.06),
                        radius: isHovering ? 6 : 3, x: 0, y: 1.5
                    )
            )
            .overlay(
                Capsule()
                    .strokeBorder(
                        GlassPalette.specularRimGradient(colorScheme, active: isHovering),
                        lineWidth: 0.8
                    )
            )
            .scaleEffect(isHovering ? 1.02 : 1.0)
            .animation(.easeOut(duration: 0.14), value: isHovering)
        }
        .buttonStyle(.plain)
        .disabled(disabled)
        .opacity(disabled ? 0.5 : 1.0)
        .onHover { hovering in
            isHovering = hovering
        }
    }
}

struct HitsEventRowButton: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    let item: HitsEventItem
    let onSelect: (String, String, String?, String) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 5.5) {
            HStack(spacing: 5.5) {
                Text(item.local_time)
                    .font(.system(size: 10, weight: .medium, design: .monospaced))
                    .foregroundColor(GlassPalette.secondaryLabel)

                Text("(\(item.time_ago))")
                    .font(.system(size: 9.5))
                    .foregroundColor(GlassPalette.tertiaryLabel)

                Text(item.channel_label)
                    .font(.system(size: 9.5, weight: .medium))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 1.5)
                    .background(
                        Capsule()
                            .fill(GlassPalette.microCapsuleFill(colorScheme))
                    )
                    .overlay(
                        Capsule()
                            .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.5)
                    )

                KnowledgeKindTag(kind: item.kind)

                Text("省 ~\(item.saved_formatted)")
                    .font(.system(size: 9.5, weight: .semibold, design: .rounded).monospacedDigit())
                    .foregroundColor(GlassPalette.primaryLabel)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 1.5)
                    .background(
                        Capsule()
                            .fill(GlassPalette.microCapsuleFill(colorScheme))
                    )
                    .overlay(
                        Capsule()
                            .strokeBorder(GlassPalette.specularRimGradient(colorScheme, active: true), lineWidth: 0.5)
                    )

                Spacer()

                Image(systemName: "chevron.right")
                    .font(.system(size: 9, weight: .semibold))
                    .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
            }

            Text(item.title)
                .font(.system(size: 12, weight: .medium))
                .foregroundColor(GlassPalette.primaryLabel)
                .lineLimit(2)
                .multilineTextAlignment(.leading)

            if !item.query.isEmpty {
                HStack(spacing: 4.5) {
                    Image(systemName: "magnifyingglass")
                        .font(.system(size: 9))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                    Text(item.query)
                        .font(.system(size: 10.5))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .lineLimit(1)
                }
            }

            HStack(spacing: 4) {
                Text(item.session_short)
                    .font(.system(size: 9.5, weight: .regular, design: .monospaced))
                    .foregroundColor(GlassPalette.tertiaryLabel)
                if !item.task_title.isEmpty {
                    Text("·")
                        .foregroundColor(GlassPalette.tertiaryLabel)
                    Text(item.task_title)
                        .font(.system(size: 10))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .lineLimit(1)
                } else if !item.workspace.isEmpty {
                    Text("·")
                        .foregroundColor(GlassPalette.tertiaryLabel)
                    Text(item.workspace)
                        .font(.system(size: 10))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                        .lineLimit(1)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10.5)
        .liquidDroplet(cornerRadius: 15, emphasized: isHovering, activeRim: isHovering)
        .contentShape(RoundedRectangle(cornerRadius: 15, style: .continuous))
        .onTapGesture {
            onSelect(item.kind, item.subject, item.workspace, item.title)
        }
        .accessibilityAddTraits(.isButton)
        .onHover { hovering in
            isHovering = hovering
        }
        .help("点击查看该条本地知识的完整经验内容")
    }
}

struct HitsTopItemRowButton: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    let rank: Int
    let item: HitsTopItem
    let onSelect: (String, String, String?, String) -> Void

    var body: some View {
        HStack(spacing: 9) {
            Text("#\(rank)")
                .font(.system(size: 11, weight: .semibold, design: .rounded).monospacedDigit())
                .foregroundColor(GlassPalette.secondaryLabel)
                .frame(width: 24, height: 24)
                .background(
                    Circle()
                        .fill(GlassPalette.microCapsuleFill(colorScheme))
                )
                .overlay(
                    Circle()
                        .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.5)
                )

            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 5.5) {
                    KnowledgeKindTag(kind: item.kind)
                    Text(item.workspace)
                        .font(.system(size: 10))
                        .foregroundColor(GlassPalette.tertiaryLabel)
                        .lineLimit(1)
                    Spacer()
                    Text("命中 \(item.hit_count) 次 · 省 ~\(item.window_saved_formatted)")
                        .font(.system(size: 10, weight: .semibold, design: .rounded).monospacedDigit())
                        .foregroundColor(GlassPalette.primaryLabel)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(
                            Capsule()
                                .fill(GlassPalette.microCapsuleFill(colorScheme))
                        )
                        .overlay(
                            Capsule()
                                .strokeBorder(GlassPalette.specularRimGradient(colorScheme, active: true), lineWidth: 0.55)
                        )
                }

                Text(item.title)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundColor(GlassPalette.primaryLabel)
                    .lineLimit(2)
                    .multilineTextAlignment(.leading)

                Text("首次获取耗 ~\(item.acquisition_formatted) tok · 赋能 \(item.sessions_count) 个会话 · 最近 \(item.last_hit_ago)")
                    .font(.system(size: 10))
                    .foregroundColor(GlassPalette.tertiaryLabel)
            }

            Image(systemName: "chevron.right")
                .font(.system(size: 9, weight: .semibold))
                .foregroundColor(isHovering ? GlassPalette.primaryLabel : GlassPalette.tertiaryLabel)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10.5)
        .liquidDroplet(cornerRadius: 15, emphasized: isHovering, activeRim: isHovering)
        .contentShape(RoundedRectangle(cornerRadius: 15, style: .continuous))
        .onTapGesture {
            onSelect(item.kind, item.subject, item.workspace, item.title)
        }
        .accessibilityAddTraits(.isButton)
        .onHover { hovering in
            isHovering = hovering
        }
        .help("点击查看该条高频知识的完整内容")
    }
}

struct HitsBreakdownView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var vm: DashboardViewModel

    var body: some View {
        VStack(spacing: 10) {
            HStack(spacing: 8) {
                LiquidCapsuleButton(
                    title: "返回概览",
                    systemImage: "chevron.left",
                    disabled: false,
                    action: { vm.showList(.overview) }
                )

                Spacer()

                if vm.hitsReport != nil {
                    LiquidCapsuleButton(
                        title: "复制报表",
                        systemImage: "doc.on.doc",
                        disabled: false,
                        action: { vm.copyHitsReportMarkdown() }
                    )
                }
            }

            if let report = vm.hitsReport {
                summaryHeroCard(report)

                LiquidSegmentedBar(
                    selection: $vm.hitsSubTab,
                    leftTitle: "逐条命中明细 (\(report.events.count))",
                    rightTitle: "高频经验排行 (\(report.top_items.count))"
                )

                ScrollView(.vertical, showsIndicators: false) {
                    VStack(spacing: 8) {
                        if vm.hitsSubTab == 0 {
                            if report.events.isEmpty {
                                VStack(spacing: 6) {
                                    Text("近 24 小时暂无新命中记录")
                                        .font(.system(size: 11.5, weight: .medium))
                                        .foregroundColor(GlassPalette.secondaryLabel)
                                    if !report.recent_fallback_events.isEmpty {
                                        Text("以下为最近历史命中记录（点击可查看经验全文）")
                                            .font(.system(size: 10))
                                            .foregroundColor(GlassPalette.tertiaryLabel)
                                    }
                                }
                                .padding(.vertical, 8)

                                ForEach(report.recent_fallback_events) { ev in
                                    HitsEventRowButton(item: ev) { kind, subject, ws, title in
                                        vm.openKnowledgeDetail(
                                            kind: kind,
                                            subject: subject,
                                            workspace: ws,
                                            fallbackTitle: title
                                        )
                                    }
                                }
                            } else {
                                ForEach(report.events) { ev in
                                    HitsEventRowButton(item: ev) { kind, subject, ws, title in
                                        vm.openKnowledgeDetail(
                                            kind: kind,
                                            subject: subject,
                                            workspace: ws,
                                            fallbackTitle: title
                                        )
                                    }
                                }
                            }
                        } else {
                            if report.top_items.isEmpty {
                                VStack(spacing: 6) {
                                    Image(systemName: "chart.bar.xaxis")
                                        .font(.system(size: 22, weight: .light))
                                        .foregroundColor(GlassPalette.tertiaryLabel)
                                    Text("近 24 小时暂无排行数据")
                                        .font(.system(size: 11.5, weight: .medium))
                                        .foregroundColor(GlassPalette.secondaryLabel)
                                }
                                .frame(maxWidth: .infinity)
                                .padding(.vertical, 36)
                            } else {
                                ForEach(Array(report.top_items.enumerated()), id: \.element.id) { idx, topItem in
                                    HitsTopItemRowButton(rank: idx + 1, item: topItem) { kind, subject, ws, title in
                                        vm.openKnowledgeDetail(
                                            kind: kind,
                                            subject: subject,
                                            workspace: ws,
                                            fallbackTitle: title
                                        )
                                    }
                                }
                            }
                        }
                    }
                    .padding(.vertical, 2)
                }
            } else if vm.isLoadingHits {
                Spacer()
                ProgressView("正在汇总近 24 小时知识命中明细…")
                    .font(.system(size: 12))
                Spacer()
            } else {
                Spacer()
                Text(vm.hitsError ?? "未能加载命中明细")
                    .font(.system(size: 12))
                    .foregroundColor(GlassPalette.secondaryLabel)
                Spacer()
            }
        }
    }

    private func summaryHeroCard(_ report: HitsBreakdownReport) -> some View {
        VStack(alignment: .leading, spacing: 7.5) {
            HStack(alignment: .firstTextBaseline, spacing: 7) {
                Text("~\(report.window_saved_formatted)")
                    .font(.system(size: 23, weight: .bold, design: .rounded).monospacedDigit())
                    .foregroundColor(GlassPalette.primaryLabel)
                Text("Tokens 近 24h 净节省")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundColor(GlassPalette.primaryLabel)
                Spacer()
                Text("累计总省 ~\(report.total_saved_formatted)")
                    .font(.system(size: 10.5, weight: .medium, design: .rounded).monospacedDigit())
                    .foregroundColor(GlassPalette.secondaryLabel)
            }

            HStack(spacing: 5.5) {
                statChip("24h 命中 \(report.window_hits) 次")
                statChip("涉及 \(report.distinct_items) 条经验")
                statChip("赋能 \(report.distinct_sessions) 个会话")
                statChip(String(format: "回报 %.1f×", report.roi_multiple))
            }

            if !report.channels.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 5.5) {
                        ForEach(report.channels) { ch in
                            Text("\(ch.label) ×\(ch.count)")
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundColor(GlassPalette.secondaryLabel)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2)
                                .background(
                                    Capsule()
                                        .fill(GlassPalette.recessedChannelFill(colorScheme))
                                )
                        }
                    }
                }
            }
        }
        .padding(11.5)
        .liquidDroplet(cornerRadius: 16, emphasized: true, activeRim: true, interactiveHover: false)
    }

    private func statChip(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 10, weight: .medium))
            .foregroundColor(GlassPalette.secondaryLabel)
            .padding(.horizontal, 7)
            .padding(.vertical, 2.5)
            .background(
                Capsule()
                    .fill(GlassPalette.microCapsuleFill(colorScheme))
            )
            .overlay(
                Capsule()
                    .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.5)
            )
    }
}

private struct InvestigationRecordView: View {
    let row: InvestigationReport.Record

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            if !row.isBaseline {
                Text(row.net_ms == nil ? "暂不可比" : "预计" + comparisonText(row.net_ms)).fontWeight(.semibold)
            }
            Text(row.comparison)
            Text(row.evidence).foregroundColor(GlassPalette.secondaryLabel)
            if row.proof.hasPrefix("hook:") {
                Text("会话：\(row.proof.dropFirst(5))").foregroundColor(GlassPalette.secondaryLabel)
            } else if row.proof != "bundle" && !row.proof.hasPrefix("auto:") {
                Text("任务：\(row.episode)").foregroundColor(GlassPalette.secondaryLabel)
            }
            if row.proof.hasPrefix("run:") {
                Text("验证记录：\(row.proof.dropFirst(4).prefix(12))").foregroundColor(GlassPalette.secondaryLabel)
            }
        }
        .font(.caption)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct InvestigationTimeView: View {
    @ObservedObject var vm: DashboardViewModel
    @State private var report: InvestigationReport?
    @State private var failed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                LiquidCapsuleButton(title: "返回概览", systemImage: "chevron.left", disabled: false) {
                    vm.showList(.overview)
                }
                Spacer()
                Text("排查时间明细").font(.headline)
            }
            if let tg = vm.snapshot?.time_gauge {
                HStack(spacing: 10) {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(tg.compared == 0 ? "暂无可比记录" : "累计净省 ~\(tg.total_net_formatted)")
                            .font(.system(size: 14, weight: .bold, design: .rounded).monospacedDigit())
                            .foregroundColor(GlassPalette.primaryLabel)
                        Text("原需 ~\(tg.total_baseline_formatted) → 命中后实耗 \(tg.total_active_formatted) · 提速 \(String(format: "%.1f×", tg.speedup_multiple))")
                            .font(.system(size: 10.5))
                            .foregroundColor(GlassPalette.secondaryLabel)
                        Text("双方计时：\(comparisonText(tg.timed_net_ms)) · 含锚点基线估算：\(comparisonText(tg.estimated_net_ms))")
                            .font(.system(size: 10))
                            .foregroundColor(GlassPalette.tertiaryLabel)
                    }
                    Spacer()
                }
                .padding(10)
                .liquidDroplet(cornerRadius: 14)
            } else if let totals = vm.snapshot?.investigation_time {
                Text("双方计时：\(comparisonText(totals.timed_net_ms)) · 含估算：\(comparisonText(totals.estimated_net_ms))")
                    .font(.caption)
            }
            if let report = report {
                if report.records.isEmpty {
                    Text("尚无已完成的经验复用排查记录。\n会话通过 Hook 命中经验并完成回合后将自动统计。")
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .multilineTextAlignment(.center)
                } else {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 6) {
                            ForEach(report.records) { row in
                                Button {
                                    vm.openKnowledgeDetail(kind: row.kind, subject: row.subject,
                                                           workspace: row.workspace, fallbackTitle: row.title)
                                } label: {
                                    VStack(alignment: .leading, spacing: 4) {
                                        Text(row.title).font(.system(size: 12, weight: .semibold))
                                        InvestigationRecordView(row: row)
                                        Text(row.workspace).font(.caption)
                                    }
                                    .multilineTextAlignment(.leading)
                                    .padding(9)
                                    .liquidDroplet(cornerRadius: 12)
                                    .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                                .help("查看该经验的当前版本")
                            }
                        }
                    }
                }
            } else if failed {
                Button("未能读取时间明细，点击重试") { vm.catalogRevision += 1 }
            } else {
                ProgressView("正在读取时间明细…")
            }
            Spacer(minLength: 0)
        }
        .task(id: vm.catalogRevision) {
            let cli = vm.cli
            let next = await Task.detached(priority: .userInitiated) { () -> InvestigationReport? in
                guard let data = cli.executeJSON(["menubar-time"]) else { return nil }
                return try? JSONDecoder().decode(InvestigationReport.self, from: data)
            }.value
            guard !Task.isCancelled else { return }
            report = next
            failed = next == nil
        }
    }
}

// MARK: - What We Learned

struct LearningHomeView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var vm: DashboardViewModel
    @State private var workspace: String
    @State private var days = 1
    @State private var topic = ""
    @State private var home: LearningHome?
    @State private var expandedPairId: String? = nil
    @State private var expandedReview: [String] = []
    @State private var reviewAction: LearningHome.ReviewAction?
    @State private var reviewInput = ""
    @State private var reviewReply: (key: [String], message: String)?
    @State private var failed = false

    init(vm: DashboardViewModel) {
        self.vm = vm
        let snap = vm.snapshot
        _workspace = State(initialValue: vm.preferredLearningWorkspace ?? snap?.learning_today?.workspace ?? snap?.primary_workspace
                           ?? snap?.resolvedWorkspaces.first?.id ?? "")
    }

    private var workspaces: [WorkspaceSummaryItem] { vm.snapshot?.resolvedWorkspaces ?? [] }
    private var readingKey: [String] {
        let summary = vm.snapshot?.learning_today
        return [workspace, String(days), String(vm.catalogRevision), summary?.date ?? "",
                summary?.revision ?? "", summary?.headline ?? "", String(summary?.count ?? 0)]
            + workspaces.map(\.id).sorted()
    }
    private var current: LearningHome? {
        guard let home = home, home.workspace == workspace, home.days == days else { return nil }
        return home
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                LiquidCapsuleButton(title: "返回概览", systemImage: "chevron.left", disabled: false) {
                    vm.showList(.overview)
                }
                Spacer()
                Text("What We Learned").font(.headline)
                Spacer()
                LiquidCapsuleButton(title: "学习页", systemImage: "arrow.up.right.square",
                                    disabled: workspace.isEmpty || vm.isBusyAction) {
                    vm.openLearningPage(workspace: workspace, days: days)
                }
                .help("在浏览器中打开本地互动学习页")
            }
            if workspaces.isEmpty {
                VStack(spacing: 10) {
                    Text("选择工作区，开始记录你和 Agent 学到的经验。")
                    Button("添加工作区") { vm.showList(.workspaces) }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                HStack {
                    Picker("工作区", selection: $workspace) {
                        ForEach(workspaces) { ws in Text(ws.id).tag(ws.id) }
                    }
                    .labelsHidden()
                    Picker("时间范围", selection: $days) {
                        Text("今天").tag(1)
                        Text("近 7 天").tag(7)
                    }
                    .pickerStyle(.segmented).labelsHidden().frame(width: 132)
                }
                if let report = current {
                    content(report)
                } else if failed {
                    VStack(spacing: 8) {
                        Text("未能读取学习记录")
                        Button("重试") { vm.catalogRevision += 1 }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ProgressView("正在读取工作区经验…").frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
        }
        .task(id: readingKey) {
            guard !workspaces.isEmpty else {
                if !workspace.isEmpty { workspace = "" }
                home = nil
                return
            }
            guard workspaces.contains(where: { $0.id == workspace }) else {
                workspace = workspaces[0].id
                return
            }
            failed = false
            if current == nil {
                topic = ""
                expandedReview = []
                reviewReply = nil
                reviewAction = nil
                reviewInput = ""
            }
            home = nil
            let cli = vm.cli
            let args = ["learning-home", "--workspace", workspace, "--days", String(days)]
            let report = await Task.detached(priority: .userInitiated) { () -> LearningHome? in
                guard let data = cli.executeJSON(args) else { return nil }
                return try? JSONDecoder().decode(LearningHome.self, from: data)
            }.value
            guard !Task.isCancelled else { return }
            if let report = report, report.workspace == workspace, report.days == days {
                if !report.items.contains(where: { $0.category == topic }) { topic = "" }
                if !expandedReview.isEmpty {
                    let updated = report.review_cards?.first { reviewKey($0).dropLast() == expandedReview.dropLast() }
                    let newKey = updated.map(reviewKey) ?? []
                    if newKey != expandedReview {
                        // Never apply an unsubmitted draft or confirmation to a newer revision.
                        reviewAction = nil
                        reviewInput = ""
                        if reviewReply?.key == expandedReview, !newKey.isEmpty {
                            reviewReply = (newKey, "已刷新，请核对最新内容。")
                        }
                        expandedReview = newKey
                    }
                }
                home = report
            } else {
                failed = true
            }
        }
    }

    private func reviewKey(_ card: LearningHome.ReviewCard) -> [String] {
        [workspace, String(days), card.kind, card.id, String(card.version)]
    }

    private func submit(_ action: LearningHome.ReviewAction, for card: LearningHome.ReviewCard) {
        let key = reviewKey(card)
        guard !vm.isBusyAction, workspaces.contains(where: { $0.id == workspace }),
              current?.review_cards?.contains(card) == true, card.version > 0,
              card.actions.contains(action), !card.id.isEmpty else { return }
        let input = action.input ? reviewInput.trimmingCharacters(in: .whitespacesAndNewlines) : nil
        if let input = input, input.isEmpty || input.utf8.count > 12000 { return }
        vm.isBusyAction = true
        let cli = vm.cli
        let args = ["learning-action", "--workspace", workspace, "--kind", card.kind, "--id", card.id,
                    "--version", String(card.version), "--action", action.action, "--approve"]
                    + (action.input ? ["--value-stdin"] : [])
        Task {
            let result = await Task.detached(priority: .userInitiated) { () -> LearningHome.Receipt? in
                guard let data = cli.executeJSON(args, input: input) else { return nil }
                return try? JSONDecoder().decode(LearningHome.Receipt.self, from: data)
            }.value
            vm.isBusyAction = false
            vm.catalogRevision += 1
            guard workspace == key[0], String(days) == key[1] else { return }
            if let result = result, result.status == "DONE" {
                reviewReply = (key, result.message)
                expandedReview = key
                reviewAction = nil
                reviewInput = ""
            } else {
                reviewReply = (key, "操作未完成。请核对最新版本、输入和权限。")
            }
        }
    }

    @ViewBuilder private func reviewControls(_ card: LearningHome.ReviewCard) -> some View {
        if let action = reviewAction, card.actions.contains(action) {
            if action.input {
                if action.action == "anchor" {
                    Text("工作区相对路径 # 精确源码声明，例如 core.py # class Core").font(.caption)
                } else if ["module", "mechanism"].contains(action.action) {
                    Text("使用简短标签，可包含文字、数字、点、下划线和连字符。").font(.caption)
                } else if action.action == "ask_host" {
                    Text("提交后会交给已授权的宿主处理。请勿填写敏感内容。").font(.caption)
                }
                TextField("请输入内容 · \(action.label)", text: $reviewInput, axis: .vertical)
                    .lineLimit(1...6).textFieldStyle(.roundedBorder)
                if reviewInput.utf8.count > 12000 {
                    Text("内容过长，请缩短后再提交。").font(.caption).foregroundColor(.orange)
                }
            } else {
                Text(action.action == "publish" ? "请核对上方原文。确认后，Agent 可在相关任务中使用这条长期经验。"
                     : action.action == "review" ? "请核对来源和原文。保存的讲解仍属于待验证推断。"
                     : action.action == "keep_reply" ? "确认将这条回答保留到本地学习记录？"
                     : action.action == "drop_reply" ? "确认丢弃这条回答？" : "确认忽略当前版本？")
                    .font(.callout)
            }
            HStack {
                Button("取消") { reviewAction = nil; reviewInput = "" }
                Button(action.input ? "提交 · \(action.label)" : "确认 · \(action.label)") { submit(action, for: card) }
                    .disabled(action.input && (reviewInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                               || reviewInput.utf8.count > 12000))
            }
            .buttonStyle(.bordered)
        } else {
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 100))], alignment: .leading, spacing: 6) {
                ForEach(card.actions, id: \.action) { action in
                    Button(action.label) {
                        if action.input || ["publish", "review", "ignore", "keep_reply", "drop_reply"].contains(action.action) {
                            reviewAction = action
                            reviewInput = action.value ?? ""
                        } else { submit(action, for: card) }
                    }.buttonStyle(.bordered).controlSize(.small)
                }
            }
        }
    }

    @ViewBuilder private func reviewArea(_ report: LearningHome) -> some View {
        let highlights = (report.highlights ?? []).filter {
            report.items.indices.contains($0) && report.items[$0].needs_correction != true
        }.prefix(3)
        if !highlights.isEmpty {
            Label("值得复习", systemImage: "star").font(.caption).foregroundColor(.secondary)
            ForEach(Array(highlights), id: \.self) { index in
                let item = report.items[index]
                Button(item.title) { inspect(item) }.buttonStyle(.link).multilineTextAlignment(.leading)
            }
        }
        if days == 7, let changes = report.weekly_changes, !changes.isEmpty {
            DisclosureGroup("本周的变化 · \(changes.count)") {
                ForEach(Array(changes.enumerated()), id: \.offset) { _, text in
                    Text(verbatim: text).font(.callout).frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }
        let cards = report.review_cards ?? []
        if let reply = reviewReply, reply.key[0] == workspace, reply.key[1] == String(days),
           !cards.contains(where: { reviewKey($0) == reply.key }) {
            Text(verbatim: reply.message).font(.callout)
        }
        if !cards.isEmpty {
            Label("复核与练习 · \(cards.count)", systemImage: "book").font(.caption).foregroundColor(.secondary)
            ForEach(cards, id: \.rowID) { card in
                let key = reviewKey(card)
                DisclosureGroup(isExpanded: Binding(get: { expandedReview == key }, set: { open in
                    expandedReview = open ? key : []
                    reviewAction = nil
                    reviewInput = ""
                })) {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(verbatim: card.body).font(.callout).lineLimit(nil).fixedSize(horizontal: false, vertical: true)
                        if let reply = reviewReply, reply.key == key {
                            Text(verbatim: reply.message).font(.callout).foregroundColor(.secondary)
                            Button("复制结果") { vm.copyText(reply.message, toast: "已复制，尚未发送") }.buttonStyle(.link)
                        }
                        reviewControls(card)
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(.top, 6)
                } label: {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(card.kind == "episode" ? "待复核经验" : card.kind == "dream" ? "待复核讲解" : "学习与练习")
                            .font(.caption).foregroundColor(.secondary)
                        Text(verbatim: card.title).font(.headline).fixedSize(horizontal: false, vertical: true)
                    }
                }
                .padding(10).liquidDroplet(cornerRadius: 14, interactiveHover: false)
                .disabled(vm.isBusyAction)
            }
        }
    }

    private func content(_ report: LearningHome) -> some View {
        let topics = Array(Set(report.items.map(\.category))).sorted()
        let lessons = report.items.filter { topic.isEmpty || $0.category == topic }
        let repo = report.repo_learning
        let recentPairs = repo?.recent_pairs ?? []
        let recentPriors = repo?.recent_priors ?? []
        let totalVisible = lessons.count + (topic.isEmpty ? recentPairs.count : 0)
        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(
                    recentPairs.isEmpty
                        ? "\(report.date) · 显示 \(lessons.count) / 共 \(report.count) 条"
                        : "\(report.date) · 排障实证 \(lessons.count) · PR 评审对照 \(recentPairs.count) 条"
                )
                    .font(.caption).foregroundColor(.secondary)
                    .help("涵盖本时间窗内的实证经验、排障总结与自动采集的 PR 评审对照。")
                Spacer()
                Picker("主题", selection: $topic) {
                    Text("全部主题").tag("")
                    ForEach(topics, id: \.self) { Text($0).tag($0) }
                }
                .labelsHidden().fixedSize()
            }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 10) {
                    Text(report.headline).font(.title3.weight(.semibold)).fixedSize(horizontal: false, vertical: true)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    if let pillars = repo?.pillars, topic.isEmpty {
                        repoPillarsCard(pillars)
                    }
                    if let atlas = repo?.atlas, topic.isEmpty {
                        repoAtlasCard(atlas, workspace: report.workspace)
                    }
                    if let status = report.dream_status, topic.isEmpty {
                        VStack(alignment: .leading, spacing: 5) {
                            Text(status.detail).font(.caption.weight(.semibold))
                            Text(status.next_step).font(.caption).foregroundColor(.secondary)
                            if status.authorized, status.host == "none" {
                                Button(status.local_hints ? "关闭本地收尾提醒" : "开启本地收尾提醒") {
                                    vm.toggleCaptureHints(workspace: report.workspace, enable: !status.local_hints)
                                }
                                .buttonStyle(.link).font(.caption).disabled(vm.isBusyAction)
                                .help("仅提醒当前 Agent 提交本地候选，不会授权后台云端调用。")
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(10).liquidDroplet(cornerRadius: 12, interactiveHover: false)
                    }
                    if topic.isEmpty { reviewArea(report) }
                    ForEach(Array(report.insights.enumerated()), id: \.offset) { _, insight in
                        let sources = insight.sources.filter { report.items.indices.contains($0) }.map { report.items[$0] }
                        if !sources.isEmpty && sources.count == insight.sources.count
                            && !sources.contains(where: { $0.needs_correction == true })
                            && (topic.isEmpty || sources.contains(where: { $0.category == topic })) {
                            insightCard(insight, sources: sources, model: report.mode == "model")
                        }
                    }
                    if topic.isEmpty && !recentPairs.isEmpty {
                        VStack(alignment: .leading, spacing: 7) {
                            HStack(spacing: 6) {
                                Image(systemName: "arrow.left.arrow.right.square")
                                    .font(.system(size: 11.5, weight: .semibold))
                                    .foregroundColor(.accentColor)
                                Text("PR 评审代码对照 · 新增 \(repo?.pillars.recent_pairs_count ?? recentPairs.count) 条（来自 \(repo?.pillars.recent_prs_count ?? 0) 个 PR）")
                                    .font(.system(size: 11.5, weight: .semibold))
                                    .foregroundColor(GlassPalette.primaryLabel)
                                Spacer()
                            }
                            ForEach(recentPairs) { pair in
                                prContrastCard(pair)
                            }
                        }
                    }
                    if topic.isEmpty && !recentPriors.isEmpty {
                        VStack(alignment: .leading, spacing: 6) {
                            HStack(spacing: 6) {
                                Image(systemName: "cpu")
                                    .font(.system(size: 11, weight: .semibold))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                Text("已同步模块架构先验 · \(repo?.pillars.recent_priors_count ?? recentPriors.count) 个模块")
                                    .font(.system(size: 11, weight: .semibold))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                Spacer()
                            }
                            ForEach(recentPriors.prefix(5)) { prior in
                                HStack(spacing: 6) {
                                    Text(prior.module_key)
                                        .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                                        .foregroundColor(GlassPalette.primaryLabel)
                                        .lineLimit(1)
                                    Spacer()
                                    Text("\(prior.file_count) 文件 · \(prior.norms_count) 规范 · \(prior.style_pairs_count) 风格偏好")
                                        .font(.system(size: 9.5))
                                        .foregroundColor(GlassPalette.secondaryLabel)
                                }
                                .padding(.horizontal, 9)
                                .padding(.vertical, 6)
                                .liquidDroplet(cornerRadius: 10, interactiveHover: false)
                            }
                        }
                    }
                    if totalVisible == 0 && (report.review_cards ?? []).isEmpty {
                        Text(days == 1 ? "今天还没有新增经验或 PR 评审对照。切换到近 7 天，看看此前的收获。" : "本周尚无新记录。完成排障验证或开启自动 PR 采集后，收获会出现在这里。")
                            .foregroundColor(.secondary).padding(.vertical, 10)
                    }
                    ForEach(lessons) { item in
                        VStack(alignment: .leading, spacing: 6) {
                            Text("\(item.category) · \(item.attribution)").font(.caption).foregroundColor(.secondary)
                            Text(item.title).font(.headline)
                            if !item.why.isEmpty { Text(item.why) }
                            if item.needs_correction != true && !item.takeaway.isEmpty { Text("下次尝试 · \(item.takeaway)").fontWeight(.medium) }
                            HStack {
                                Button("查看依据") { inspect(item) }
                                Spacer()
                                if item.needs_correction != true { questionButton(item.question) }
                            }.buttonStyle(.link).font(.caption)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading).padding(11)
                        .liquidDroplet(cornerRadius: 14, interactiveHover: false)
                    }
                }
                .textSelection(.enabled).padding(.vertical, 3)
            }
            .id(topic)
        }
    }

    private func repoPillarsCard(_ p: LearningHome.RepoPillars) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("仓库理解三支柱（写代码前自动注入）")
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundColor(GlassPalette.secondaryLabel)
            HStack(spacing: 6) {
                pillarTile(
                    icon: "doc.text.magnifyingglass",
                    title: "读代码先验",
                    primary: "\(p.priors_count) 模块",
                    sub: "\(p.indexed_files) 文件 · \(p.norms_count) 规范"
                )
                pillarTile(
                    icon: "checkmark.seal",
                    title: "运行实证",
                    primary: "\(p.active_memos_count) 经验",
                    sub: "\(p.verified_claims_count) 实证 · \(p.verified_solutions_count) 流程"
                )
                pillarTile(
                    icon: "arrow.left.arrow.right",
                    title: "PR 评审对照",
                    primary: "\(p.active_pairs_total) 有效",
                    sub: (p.recent_pairs_count > 0 ? "本时段 +\(p.recent_pairs_count)" : "门禁 \(p.active_rulepacks_count)")
                )
            }
        }
        .padding(10)
        .liquidDroplet(cornerRadius: 13, emphasized: p.recent_pairs_count > 0, interactiveHover: false)
    }

    private func repoAtlasCard(_ atlas: LearningHome.RepoAtlasOverview, workspace: String) -> some View {
        let cols = [GridItem(.flexible(), spacing: 6), GridItem(.flexible(), spacing: 6), GridItem(.flexible(), spacing: 6)]
        let autoOn = atlas.auto_learn?.enabled == true
        let backend = atlas.auto_learn?.backend ?? "active_session_only"
        return VStack(alignment: .leading, spacing: 7) {
            VStack(alignment: .leading, spacing: 5) {
                HStack(spacing: 5) {
                    Image(systemName: "square.grid.3x3.topleft.filled")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundColor(.accentColor)
                    Text(
                        atlas.synced
                            ? "工程知识周期表 · \(atlas.total_slots) 格（\(String(format: "%.0f", atlas.completeness_pct))%）"
                            : "工程知识周期表 · 尚未初始化"
                    )
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundColor(GlassPalette.primaryLabel)
                    .lineLimit(1)
                    Spacer(minLength: 4)
                }
                HStack(spacing: 6) {
                    Button {
                        vm.toggleAtlasAutoLearn(workspace: workspace, enable: !autoOn)
                    } label: {
                        HStack(spacing: 3) {
                            Circle()
                                .fill(autoOn ? GlassPalette.onlineDot : GlassPalette.standbyDot)
                                .frame(width: 5, height: 5)
                            Text(autoOn ? "自动研学: 开" : "自动研学: 关")
                                .font(.system(size: 9.5, weight: .semibold))
                        }
                        .foregroundColor(autoOn ? GlassPalette.primaryLabel : GlassPalette.secondaryLabel)
                        .padding(.horizontal, 6.5)
                        .padding(.vertical, 2.5)
                        .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                    }
                    .buttonStyle(.plain)
                    .disabled(vm.isBusyAction)
                    .help(
                        autoOn
                            ? (backend == "active_session_only"
                                ? "已开启：日常 Copilot/Codex 会话自动逐格补课并点亮周期表（配 Ollama 或后台 CLI 后可夜间无人值守）"
                                : "已开启：空闲后台（\(backend)）+ 日常会话双引擎自动逐格研学")
                            : "点击开启周期表自动研学：空闲后台或日常会话自动逐格精读并锚定 Repo Delta"
                    )
                    if atlas.synced {
                        Button {
                            vm.openRepoAtlasPage(workspace: workspace)
                        } label: {
                            Text("知识图谱 ↗")
                                .font(.system(size: 9.5, weight: .semibold))
                                .foregroundColor(.accentColor)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2.5)
                                .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                        }
                        .buttonStyle(.plain)
                        .disabled(vm.isBusyAction)
                        .help("在浏览器中打开完整的交互式「仓库知识架构图谱」（含周期表、分层依赖图、抽象升华主法则与收敛曲线）")

                        Button {
                            vm.evolveWorkspaceNow(workspace: workspace)
                        } label: {
                            Text("增量进化")
                                .font(.system(size: 9.5, weight: .semibold))
                                .foregroundColor(GlassPalette.onlineDot)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2.5)
                                .background(Capsule().fill(GlassPalette.onlineDot.opacity(colorScheme == .dark ? 0.18 : 0.11)))
                        }
                        .buttonStyle(.plain)
                        .disabled(vm.isBusyAction)
                        .help("立刻执行轻量增量进化（吸收新 PR + 零误报剪枝 + 刷新收敛分与知识图谱）")
                    } else {
                        Button("立即建表") {
                            vm.syncRepoAtlasNow(workspace: workspace)
                        }
                        .buttonStyle(.plain)
                        .font(.system(size: 9.5, weight: .semibold))
                        .foregroundColor(.accentColor)
                        .disabled(vm.isBusyAction)
                    }
                    Spacer(minLength: 0)
                }
            }
            if atlas.synced && !atlas.slots.isEmpty {
                LazyVGrid(columns: cols, spacing: 6) {
                    ForEach(atlas.slots) { slot in
                        let tint = atlasMaturityColor(slot.maturity)
                        VStack(alignment: .leading, spacing: 2) {
                            HStack(spacing: 3) {
                                Circle().fill(tint).frame(width: 5.5, height: 5.5)
                                Text(slot.maturity_label)
                                    .font(.system(size: 8.5, weight: .semibold))
                                    .foregroundColor(tint)
                                    .lineLimit(1)
                            }
                            Text(slot.title)
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundColor(GlassPalette.primaryLabel)
                                .lineLimit(1)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 6.5)
                        .padding(.vertical, 5)
                        .background(
                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                .fill(tint.opacity(colorScheme == .dark ? 0.14 : 0.08))
                        )
                        .help(slot.repo_delta_preview.isEmpty ? slot.question : slot.repo_delta_preview)
                    }
                }
            } else {
                Text("点击「立即建表」，自动将源码图谱、规范文档、PR 评审对照与运行实证映射到本仓工程能力周期表，直观暴露知识盲区。")
                    .font(.system(size: 10))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(10)
        .liquidDroplet(cornerRadius: 13, interactiveHover: false)
    }

    private func atlasMaturityColor(_ maturity: String) -> Color {
        switch maturity {
        case "RUNTIME_VERIFIED": return GlassPalette.onlineDot
        case "PR_CORROBORATED": return Color.accentColor
        case "EXPLORED": return Color.teal
        case "STATIC_MAPPED": return Color.secondary
        case "DRIFTED": return Color.orange
        default: return Color.gray.opacity(0.6)
        }
    }

    private func pillarTile(icon: String, title: String, primary: String, sub: String) -> some View {
        VStack(alignment: .leading, spacing: 2.5) {
            HStack(spacing: 3.5) {
                Image(systemName: icon)
                    .font(.system(size: 9.5, weight: .semibold))
                    .foregroundColor(.accentColor)
                Text(title)
                    .font(.system(size: 9.5, weight: .medium))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .lineLimit(1)
            }
            Text(primary)
                .font(.system(size: 12, weight: .semibold))
                .foregroundColor(GlassPalette.primaryLabel)
                .lineLimit(1)
            Text(sub)
                .font(.system(size: 9))
                .foregroundColor(GlassPalette.secondaryLabel)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 7)
        .padding(.vertical, 6)
        .background(
            RoundedRectangle(cornerRadius: 9, style: .continuous)
                .fill(GlassPalette.microCapsuleFill(colorScheme))
        )
    }

    private func prContrastCard(_ pair: LearningHome.RepoContrastPair) -> some View {
        let isExpanded = expandedPairId == pair.pair_id
        let prBadge = pair.source_review_id
            .replacingOccurrences(of: "ado-pr-", with: "PR #")
            .replacingOccurrences(of: "gh-pr-", with: "PR #")
        return VStack(alignment: .leading, spacing: 6) {
            Button {
                withAnimation(.easeInOut(duration: 0.16)) {
                    expandedPairId = isExpanded ? nil : pair.pair_id
                }
            } label: {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 5) {
                        if !pair.module_key.isEmpty {
                            Text(pair.module_key)
                                .font(.system(size: 9.5, weight: .semibold, design: .monospaced))
                                .foregroundColor(.accentColor)
                                .lineLimit(1)
                        }
                        Text(pair.category_label)
                            .font(.system(size: 9.5, weight: .medium))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 1)
                            .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                        if pair.origin == "self_pr_rework" {
                            Text("自返工")
                                .font(.system(size: 9, weight: .semibold))
                                .foregroundColor(.orange)
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1)
                                .background(Capsule().fill(Color.orange.opacity(colorScheme == .dark ? 0.20 : 0.12)))
                        }
                        Spacer(minLength: 4)
                        Text(prBadge)
                            .font(.system(size: 9.5, weight: .medium))
                            .foregroundColor(GlassPalette.secondaryLabel)
                        if pair.has_code_contrast {
                            Text("含代码对照")
                                .font(.system(size: 9, weight: .semibold))
                                .foregroundColor(GlassPalette.onlineDot)
                        }
                        Image(systemName: isExpanded ? "chevron.up" : "chevron.down")
                            .font(.system(size: 9, weight: .semibold))
                            .foregroundColor(GlassPalette.secondaryLabel)
                    }
                    Text(pair.summary)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundColor(GlassPalette.primaryLabel)
                        .multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if isExpanded {
                VStack(alignment: .leading, spacing: 6) {
                    if !pair.path.isEmpty {
                        let loc = pair.line.map { ":\($0)" } ?? ""
                        let sym = pair.symbol.isEmpty ? "" : " · \(pair.symbol)"
                        Text("\(pair.path)\(loc)\(sym)")
                            .font(.system(size: 9.5, design: .monospaced))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    if !pair.critique.isEmpty {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("💬 评审意见")
                                .font(.system(size: 9.5, weight: .semibold))
                                .foregroundColor(GlassPalette.secondaryLabel)
                            Text(pair.critique)
                                .font(.system(size: 10.5))
                                .foregroundColor(GlassPalette.primaryLabel)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    if !pair.rejected_snippet.isEmpty {
                        codeDiffBlock(
                            label: "❌ 改前写法（被打回）",
                            code: pair.rejected_snippet,
                            tint: Color.red
                        )
                    }
                    if !pair.chosen_snippet.isEmpty {
                        codeDiffBlock(
                            label: "✅ 改后写法（已采纳）",
                            code: pair.chosen_snippet,
                            tint: Color.green
                        )
                    }
                    if !pair.author_reply.isEmpty {
                        Text("📝 作者说明：\(pair.author_reply)")
                            .font(.system(size: 10))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .padding(.top, 2)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .liquidDroplet(cornerRadius: 13, interactiveHover: false)
    }

    private func codeDiffBlock(label: String, code: String, tint: Color) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(label)
                .font(.system(size: 9.5, weight: .semibold))
                .foregroundColor(tint)
            Text(code)
                .font(.system(size: 9.5, design: .monospaced))
                .foregroundColor(GlassPalette.primaryLabel)
                .fixedSize(horizontal: false, vertical: true)
                .padding(6.5)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .fill(tint.opacity(colorScheme == .dark ? 0.14 : 0.08))
                )
        }
    }

    private func insightCard(_ insight: LearningHome.Insight, sources: [LearningHome.Lesson], model: Bool) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Label(model ? "AI 推断，待验证" : "复盘提示 · 结合原始记录核实",
                  systemImage: model ? "sparkles" : "bookmark").font(.caption).foregroundColor(.secondary)
            Text(insight.title).font(.headline)
            Text(insight.why)
            Text("可迁移的原理 · \(insight.principle)").fontWeight(.medium)
            Text("下次尝试 · \(insight.try_next)")
            ForEach(sources) { item in
                Button("依据 · \(item.title)") { inspect(item) }.lineLimit(2)
            }
            let request = model ? "解释以下待验证的推断，并举出反例。" : "结合原始记录解释这条复盘提示的适用范围。"
            questionButton("请围绕「\(insight.title)」\(request)\n\(insight.principle)\n\(insight.question)")
        }
        .buttonStyle(.link).frame(maxWidth: .infinity, alignment: .leading).padding(12)
        .liquidDroplet(cornerRadius: 14, emphasized: true, interactiveHover: false)
    }

    private func inspect(_ item: LearningHome.Lesson) {
        vm.openKnowledgeDetail(kind: item.kind, subject: item.subject, workspace: workspace, fallbackTitle: item.title)
    }

    @ViewBuilder private func questionButton(_ question: String) -> some View {
        if !question.isEmpty {
            Button("复制追问给 Agent") { vm.copyText(question, toast: "追问已复制，尚未发送") }
                .help(question)
        }
    }
}

struct KnowledgeCatalogView: View {
    @ObservedObject var vm: DashboardViewModel
    let kind: KnowledgeCategory
    @State private var days = 0

    private enum LoadState {
        case loading, loaded([KnowledgeCatalog.Item]), failed
    }

    @State private var state: LoadState = .loading
    @State private var query = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                LiquidCapsuleButton(title: "返回概览", systemImage: "chevron.left", disabled: false) {
                    vm.showList(.overview)
                }
                Spacer()
                Text("全部知识")
                    .font(.headline)
            }
            Picker("知识类型", selection: Binding(get: { kind }, set: { vm.showList(.catalog($0)) })) {
                Text("经验").tag(KnowledgeCategory.memo)
                Text("已验证流程").tag(KnowledgeCategory.solution)
                Text("证据").tag(KnowledgeCategory.claim)
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            Text(kind.introduction)
                .font(.caption)
                .foregroundColor(GlassPalette.secondaryLabel)
            if kind == .memo {
                Picker("学习回顾", selection: $days) {
                    Text("全部经验").tag(0)
                    Text("近 24 小时").tag(1)
                    Text("近 7 天").tag(7)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
            }
            switch state {
            case .loading:
                ProgressView("正在读取\(kind.title)…")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            case .failed:
                VStack(spacing: 8) {
                    Text("未能读取\(kind.title)列表")
                    Button("重试") { vm.catalogRevision += 1 }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            case .loaded(let items):
                let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
                let matches = needle.isEmpty ? items : items.filter {
                    [$0.display_title, $0.preview, $0.title, $0.workspace, $0.subject].contains {
                        $0.localizedStandardContains(needle)
                    }
                }
                TextField("搜索问题、关键词或工作区", text: $query)
                    .textFieldStyle(.roundedBorder)
                Text(needle.isEmpty ? "全部工作区 · 共 \(items.count) 条" : "匹配 \(matches.count) / \(items.count) 条")
                    .font(.caption)
                    .foregroundColor(GlassPalette.secondaryLabel)
                if matches.isEmpty {
                    Text(items.isEmpty ? "暂无\(kind.title)" : "没有匹配的条目")
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ScrollView {
                        LazyVStack(spacing: 6) {
                            if kind == .claim {
                                ForEach(evidenceGroups(matches)) { group in
                                    if group.items.count > 1 {
                                        DisclosureGroup {
                                            ForEach(group.items) { item in itemButton(item) }
                                        } label: {
                                            VStack(alignment: .leading, spacing: 3) {
                                                Text(group.title).font(.subheadline)
                                                Text("\(group.workspace) · \(group.items.count) 条同标题记录")
                                                    .font(.caption).foregroundColor(GlassPalette.secondaryLabel)
                                            }
                                        }
                                        .padding(8)
                                    } else if let item = group.items.first {
                                        itemButton(item)
                                    }
                                }
                            } else {
                                ForEach(matches) { item in itemButton(item) }
                            }
                        }
                    }
                    .id(needle)
                }
            }
        }
        .task(id: "\(vm.catalogRevision)-\(kind.rawValue)-\(days)") {
            state = .loading
            let cli = vm.cli
            let args = ["menubar-list", "--kind", kind.rawValue]
                + (kind == .memo && days > 0 ? ["--days", String(days)] : [])
            let catalog = await Task.detached(priority: .userInitiated) { () -> KnowledgeCatalog? in
                guard let data = cli.executeJSON(args) else { return nil }
                return try? JSONDecoder().decode(KnowledgeCatalog.self, from: data)
            }.value
            guard !Task.isCancelled else { return }
            if let catalog = catalog, catalog.kind == kind {
                state = .loaded(catalog.items)
            } else {
                state = .failed
            }
        }
    }

    private struct EvidenceGroup: Identifiable {
        let workspace, title: String
        let items: [KnowledgeCatalog.Item]
        var id: [String] { [workspace, title] }
    }

    private func evidenceGroups(_ items: [KnowledgeCatalog.Item]) -> [EvidenceGroup] {
        let grouped = Dictionary(grouping: items) { [$0.workspace, $0.display_title] }
        return grouped.map { EvidenceGroup(workspace: $0.key[0], title: $0.key[1], items: $0.value) }
            .sorted { ($0.title, $0.workspace) < ($1.title, $1.workspace) }
    }

    private func itemButton(_ item: KnowledgeCatalog.Item) -> some View {
        Button {
            vm.openKnowledgeDetail(kind: (item.kind ?? kind).rawValue, subject: item.subject,
                                   workspace: item.workspace, fallbackTitle: item.display_title)
        } label: {
            HStack {
                VStack(alignment: .leading, spacing: 3) {
                    Text(item.display_title).font(.system(size: 12, weight: .semibold))
                        .foregroundColor(GlassPalette.primaryLabel).lineLimit(2)
                    if !item.preview.isEmpty && item.preview != item.display_title {
                        Text(item.preview).font(.caption).lineLimit(2)
                    }
                    Text(kind == .claim ? "\(item.workspace) · \(item.subject)" : item.workspace)
                        .font(.caption2).lineLimit(1)
                }
                .foregroundColor(GlassPalette.secondaryLabel)
                .multilineTextAlignment(.leading)
                Spacer()
                Image(systemName: "chevron.right").font(.caption).accessibilityHidden(true)
            }
            .padding(9)
            .liquidDroplet(cornerRadius: 12)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(item.display_title)
    }
}

private struct FeishuRelayView: View {
    @ObservedObject var vm: DashboardViewModel
    let status: FeishuStatus
    @State private var appID = ""
    @State private var secret = ""
    @State private var editing = false
    @State private var pairing: FeishuPairing?
    @State private var confirmUnpair = false
    @State private var failure: String?

    private var trimmedID: String { appID.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var validID: Bool { trimmedID.range(of: "^cli_[A-Za-z0-9_-]{1,120}$", options: .regularExpression) != nil }
    private var appIDInput: Binding<String> {
        Binding(get: { appID }, set: { value in
            appID = value
            vm.feishuAppIDDraft = validID && trimmedID != status.app_id ? trimmedID : nil
        })
    }
    private var canReuseSecret: Bool { status.configured && trimmedID == status.app_id }
    private var cleanSecret: String { secret.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var validSecret: Bool {
        cleanSecret.isEmpty ? canReuseSecret : cleanSecret.utf8.count <= 512 && cleanSecret.utf8.allSatisfy { (33...126).contains($0) }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                LiquidCapsuleButton(title: "返回概览", systemImage: "chevron.left", disabled: false) {
                    vm.showList(.overview)
                }
                Spacer()
                Text("飞书远程接力").font(.headline)
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    if status.configured {
                        connection
                        if !status.sdk_available { installSDK }
                        if editing {
                            credentials.disabled(vm.isBusyAction)
                        } else {
                            account
                            if status.paired { approvalSettings }
                            if status.awaiting_owner != true { usage }
                        }
                    } else {
                        scanSetup
                    }
                }
                .padding(.vertical, 2)
            }
        }
        .onAppear {
            appID = vm.feishuAppIDDraft ?? status.app_id ?? ""
            editing = vm.feishuAppIDDraft != nil
        }
        .onDisappear { secret = ""; pairing = nil }
        .onChange(of: status.paired) { _ in pairing = nil; confirmUnpair = false }
        .onChange(of: status.app_id) { _ in pairing = nil; confirmUnpair = false }
    }

    @ViewBuilder private var scanSetup: some View {
        VStack(spacing: 12) {
            switch vm.feishuScan {
            case .idle:
                Image(systemName: "qrcode.viewfinder").font(.system(size: 36)).foregroundColor(.accentColor)
                Text("用飞书连接这台 Mac").font(.headline)
                Text("扫码确认后，私聊机器人即可使用这台 Mac 上的 Codex。")
                scanButton("扫码连接飞书")
                if !status.sdk_available { Text("首次连接会自动安装飞书 SDK。") }
            case .preparing:
                ProgressView("正在准备飞书二维码…")
                Button("取消", action: vm.cancelFeishuScan)
            case .installing:
                ProgressView("正在为 NooMesh 安装飞书 SDK…")
                Button("取消", action: vm.cancelFeishuScan)
            case .waiting(let image, let expiry):
                Text("打开手机飞书「扫一扫」，扫码后确认").font(.headline)
                Text("只用自己的账号扫码，该账号可操作这台 Mac 的会话。请勿分享二维码。")
                TimelineView(.periodic(from: Date(), by: 1)) { context in
                    let left = Int(exactly: ceil(expiry.timeIntervalSince(context.date))) ?? 0
                    if left > 0 {
                        let modules = CGFloat(image.width)
                        let side = modules * max(1, (248 / modules).rounded())
                        Image(image, scale: 1, label: Text("飞书连接二维码"))
                            .interpolation(.none).resizable().frame(width: side, height: side)
                            .privacySensitive()
                        HStack(spacing: 12) {
                            Text(String(format: "%02d:%02d 后过期", left / 60, left % 60)).monospacedDigit()
                            Button("取消", action: vm.cancelFeishuScan)
                        }
                    } else {
                        Text("二维码已过期。")
                    }
                }
            case .connected(let message):
                Label(message, systemImage: "checkmark.circle.fill").font(.headline)
            case .failed(let message):
                Label(message, systemImage: "exclamationmark.circle").foregroundColor(.orange)
                scanButton("重新扫码")
            }
        }
        .font(.system(size: 12))
        .multilineTextAlignment(.center)
        .frame(maxWidth: .infinity)
        .fixedSize(horizontal: false, vertical: true)
        .padding(16)
        .liquidDroplet(cornerRadius: 16, interactiveHover: false)

        switch vm.feishuScan {
        case .idle, .failed:
            if let error = failure ?? status.last_error, !error.isEmpty {
                Text(error).font(.caption).foregroundColor(.red)
            }
            DisclosureGroup("手动配置已有机器人", isExpanded: Binding(get: { editing }, set: { expanded in
                editing = expanded
                if !expanded { secret = ""; vm.feishuAppIDDraft = nil }
            })) {
                if vm.isBusyAction { ProgressView().controlSize(.small) }
                if !status.sdk_available { installSDK }
                credentials
            }
            .font(.system(size: 12, weight: .medium))
            .disabled(vm.isBusyAction)
            .padding(8)
        default:
            EmptyView()
        }
    }

    private func scanButton(_ title: String) -> some View {
        Button {
            secret = ""
            editing = false
            failure = nil
            vm.startFeishuScan()
        } label: {
            Label(title, systemImage: "qrcode").font(.system(size: 13, weight: .semibold))
        }
        .buttonStyle(.borderedProminent)
        .controlSize(.large)
        .disabled(vm.isBusyAction)
    }

    private var connection: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack {
                Circle().fill(status.dotColor).frame(width: 7, height: 7)
                Text(status.label).font(.system(size: 13, weight: .semibold))
                if let id = status.app_id, !id.isEmpty {
                    Text(id).font(.system(size: 10, design: .monospaced)).lineLimit(1).truncationMode(.middle)
                }
                Spacer()
                if vm.isBusyAction { ProgressView().controlSize(.small) }
                if status.configured && !editing {
                    Button("修改凭据") {
                        appID = status.app_id ?? ""
                        editing = true
                        confirmUnpair = false
                        failure = nil
                    }.disabled(vm.isBusyAction)
                    Button(status.enabled ? "暂停" : "恢复连接") {
                        run(["feishu-config", status.enabled ? "--disable" : "--enable"])
                    }.disabled(vm.isBusyAction || (!status.enabled && !status.sdk_available))
                }
            }
            Text("配对后，直接私聊飞书机器人即可使用这台 Mac 上的专属 Codex 会话。后续消息会沿用对话上下文。请保持 Mac 唤醒并联网。")
            if let error = failure ?? status.last_error, !error.isEmpty {
                Text(error).foregroundColor(.red)
            }
        }
        .controlSize(.small)
        .font(.system(size: 11))
        .fixedSize(horizontal: false, vertical: true)
        .padding(12)
        .liquidDroplet(cornerRadius: 16, emphasized: status.connected, interactiveHover: false)
    }

    private func section(_ title: String, @ViewBuilder content: () -> some View) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title).font(.system(size: 12, weight: .semibold)).foregroundColor(GlassPalette.primaryLabel)
            content()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .font(.system(size: 11))
        .foregroundColor(GlassPalette.secondaryLabel)
        .fixedSize(horizontal: false, vertical: true)
        .padding(12)
        .liquidDroplet(cornerRadius: 16, interactiveHover: false)
    }

    private var installSDK: some View {
        section("此 Mac 缺少飞书 SDK") {
            LiquidCapsuleButton(title: "安装飞书 SDK", systemImage: "arrow.down.circle", disabled: vm.isBusyAction) {
                run(["feishu-install-sdk"])
            }
        }
    }

    private var feishuConsole: some View {
        Link("打开飞书开放平台 ↗", destination: URL(string: "https://open.feishu.cn/app")!)
            .foregroundColor(.accentColor)
    }

    private var credentials: some View {
        section("1   连接飞书机器人") {
            feishuConsole
            Text("创建企业自建应用并添加机器人。为应用申请以下两项权限，在「凭证与基础信息」中复制应用凭据。")
            Text("im:message.p2p_msg:readonly\nim:message:send_as_bot")
                .font(.system(size: 11, design: .monospaced)).textSelection(.enabled)
            HStack {
                TextField("App ID · cli_…", text: appIDInput)
                pasteButton(appIDInput, label: "粘贴 App ID")
            }
            HStack {
                SecureField(canReuseSecret ? "App Secret · 留空保留原密钥" : "App Secret", text: $secret)
                pasteButton($secret, label: "粘贴 App Secret")
            }
            if !trimmedID.isEmpty && !validID {
                Text("App ID 应以 cli_ 开头，请检查是否复制了正确的字段。")
                    .foregroundColor(.red)
            } else if !cleanSecret.isEmpty && !validSecret {
                Text("App Secret 格式有误，请重新复制应用密钥。")
                    .foregroundColor(.red)
            } else if status.paired && (!canReuseSecret || !cleanSecret.isEmpty) {
                Text("更换应用或密钥后，需要重新配对飞书账号。")
            } else {
                Text("请先粘贴 App ID，再复制密钥。关闭面板会清空密钥输入框。")
            }
            HStack {
                LiquidCapsuleButton(title: "保存并连接", systemImage: "link",
                    disabled: !status.sdk_available || !validID || !validSecret) {
                    let input = cleanSecret.isEmpty ? nil : cleanSecret
                    secret = ""
                    run(["feishu-config", "--app-id", trimmedID, "--enable"], secret: input)
                }
                if status.configured {
                    Button("取消") {
                        secret = ""
                        vm.feishuAppIDDraft = nil
                        editing = false
                        failure = nil
                    }
                }
            }
        }
    }

    private func pasteButton(_ field: Binding<String>, label: String) -> some View {
        Button {
            if let text = NSPasteboard.general.string(forType: .string) { field.wrappedValue = text }
        } label: {
            Image(systemName: "doc.on.clipboard")
        }
        .accessibilityLabel(label).help(label)
    }

    private var cardCallbackHelp: some View {
        Text("在「事件与回调 → 回调配置」选择长连接，添加「卡片回传交互」card.action.trigger，再创建版本并发布。无需新增权限。")
            .textSelection(.enabled)
    }

    private var account: some View {
        let awaitingOwner = status.awaiting_owner == true
        return section(awaitingOwner ? "扫码成功" : status.paired ? "已配对的飞书账号" : "2   发布应用并配对手机") {
            if status.paired || awaitingOwner {
                if awaitingOwner {
                    Text("用刚才扫码的账号私聊新机器人，直接发第一条消息即可。无需配对码。")
                        .font(.system(size: 13, weight: .medium)).foregroundColor(GlassPalette.primaryLabel)
                } else if let user = status.paired_user, !user.isEmpty {
                    Text(user).monospaced()
                }
                if confirmUnpair {
                    Text("解除后，该账号将无法继续控制这台 Mac。")
                    HStack {
                        Button("确认解除配对", role: .destructive) { run(["feishu-unpair"]) }
                        Button("取消") { confirmUnpair = false }
                    }.disabled(vm.isBusyAction)
                } else {
                    LiquidCapsuleButton(title: "解除配对", systemImage: "minus.circle", disabled: vm.isBusyAction) {
                        confirmUnpair = true
                    }
                }
            } else {
                feishuConsole
                Text("连接成功后，在飞书开发者后台「事件与回调 → 事件配置」选择长连接，添加「接收消息」im.message.receive_v1。")
                    .textSelection(.enabled)
                cardCallbackHelp
                Text("生成配对码后，用自己的飞书账号私聊机器人，直接发送这 8 位数字即可。配对后该账号可操作本机会话，请勿转发配对码。")
                if let ticket = pairing {
                    TimelineView(.periodic(from: Date(), by: 1)) { context in
                        let left = Int(ticket.expires_at - context.date.timeIntervalSince1970)
                        if left > 0 {
                            HStack {
                                Text(ticket.code).font(.system(size: 17, weight: .semibold, design: .monospaced))
                                    .foregroundColor(GlassPalette.primaryLabel).privacySensitive()
                                Spacer()
                                Text(String(format: "%02d:%02d 后过期", left / 60, left % 60)).monospacedDigit()
                            }
                        } else {
                            Text("配对码已过期，请重新生成。")
                        }
                    }
                }
                LiquidCapsuleButton(title: pairing == nil ? "生成配对码" : "重新生成配对码", systemImage: "key",
                                    disabled: vm.isBusyAction || !status.connected) {
                    run(["feishu-pair"])
                }
            }
        }
    }

    private var approvalSettings: some View {
        section("操作审批") {
            Toggle("Codex 自动审核", isOn: Binding(
                get: { status.autoReviewEnabled },
                set: { enabled in run(["feishu-config", enabled ? "--auto-review" : "--manual-review"]) }
            ))
            .toggleStyle(.switch)
            .controlSize(.small)
            .foregroundColor(GlassPalette.primaryLabel)
            .disabled(vm.isBusyAction)
            Text("开启后，Codex 自动审核受支持的额外权限请求，飞书不再发送审批卡片。未获批的操作会被拒绝，获批的命令可能在沙箱外运行。")
            if !status.autoReviewEnabled {
                Text("当前使用手机审批。请核对卡片上的工作目录和完整命令或文件改动，点「仅允许本次」或「拒绝」。请求无效、卡片无法送达或 3 分钟内未确认时，系统会拒绝该操作。")
            }
            Text("Codex 处理下一条飞书消息时使用新设置。在 Mac 上打开同一会话时可能沿用该模式。Codex 全局设置和 VS Code 权限保持不变。")
        }
    }

    private var usage: some View {
        section(status.paired ? "在飞书中聊天" : "3   在飞书中聊天") {
            if status.paired, let sid = status.session_id, !sid.isEmpty {
                let live = vm.snapshot?.live_sessions.first { $0.session == sid }
                Text("当前会话 · #\(sid.prefix(13)) \(live?.title ?? "")")
                    .foregroundColor(GlassPalette.primaryLabel).lineLimit(2)
            } else if status.paired {
                Text("当前会话 · 本机专属 Codex").foregroundColor(GlassPalette.primaryLabel)
            }
            Group {
                Text("新建会话").fontWeight(.semibold).foregroundColor(GlassPalette.primaryLabel)
                Text("发送 /projects 或在 /sessions 卡片上点「选择项目新建」。列表只显示已在 NooMesh 注册并在本机授权的工作区。点目标项目的「新建读写会话」，再发第一条消息，即可在该目录开启 Codex 会话。")
                Text("配对后直接发第一条普通消息，默认使用独立的空目录。发送 /new 或点「新建 Codex 会话」，下一条普通消息会在另一个空目录开启会话。也可直接发送「/new 帮我列一份出行清单」。")
                Text("新建会话时，Codex 会申请工作目录内的读写权限，实际权限受本机和组织策略限制。旧会话保留原有权限上限，只读会话仍然只读。")
            }
            Text("继续旧会话").fontWeight(.semibold).foregroundColor(GlassPalette.primaryLabel)
            Text("直接发文字即可继续当前对话。发送 /sessions 查看 Codex 的「最近」列表，标题和顺序与 Mac 一致。可在卡片上翻页，点会话 ID 切换。")
            Text("最多显示 50 个未归档的主会话，每页 6 个。列表中的飞书专属对话保留原标题。工作目录不可用的会话仍会列出，但无法选中。")
            Text("手动切换示例   /use #45e0c88c-837a").font(.system(size: 11, design: .monospaced))
            Text("发送 /codex 返回最新的飞书专属 Codex 会话，发送 /status 查看当前会话。只发一条给其他会话时，在消息前加 #会话编号 和空格。")
            Text("有 Copilot 会话在线时，点卡片上的「VS Code」查看。首次更新后请完全退出并重新打开 VS Code，保持 Copilot 会话开启。")
            if status.paired {
                Text("已有机器人也需配置卡片回调才能使用按钮。")
                feishuConsole
                cardCallbackHelp
            }
        }
    }

    private func run(_ command: [String], secret: String? = nil) {
        guard !vm.isBusyAction else { return }
        vm.isBusyAction = true
        pairing = nil
        failure = nil
        let cli = vm.cli
        let args = command + (secret == nil ? [] : ["--secret-stdin"]) + ["--approve"]
        Task {
            let data = await Task.detached(priority: .userInitiated) {
                cli.executeJSON(args, input: secret)
            }.value ?? Data()
            vm.isBusyAction = false
            if command.first == "feishu-pair" {
                pairing = try? JSONDecoder().decode(FeishuPairing.self, from: data)
                if pairing == nil { failure = "未能生成配对码，请确认机器人已连接且尚未配对。" }
            } else if command.first == "feishu-install-sdk" {
                let updated = try? JSONDecoder().decode(FeishuStatus.self, from: data)
                if updated?.sdk_available != true { failure = "飞书 SDK 安装失败，请检查网络后重试。" }
            } else if (try? JSONDecoder().decode(FeishuStatus.self, from: data)) != nil {
                vm.feishuAppIDDraft = nil
                editing = false
                confirmUnpair = false
            } else {
                failure = "操作失败，请检查飞书应用凭据与本机服务状态后重试。"
            }
            vm.refreshNow(allowReorder: false)
        }
    }
}

struct TeamsRelayGuideView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var vm: DashboardViewModel

    private var machineName: String {
        vm.snapshot?.machine_name ?? Host.current().localizedName ?? "My-Mac"
    }

    private var agentSetupPrompt: String {
        """
        请帮我在本机（\(machineName)）打通 NooMesh 的 Teams 远程接力：
        1. 先运行 `python3 ~/local-learning-runtime/tools/llr.py relay-status` 和 `inbox-status` 查看当前状态，并确认 `az account show` 已登录。
        2. 告诉我需要粘贴哪几个参数（Power Automate Workflows 的交互卡片 Webhook URL、`Environment ID`、`Flow ID`，以及可选的聊天消息读取 Reader Webhook URL；如果我有另一台已打通的 Mac，可直接复用同一套 URL/ID 并按 `--machine-name "\(machineName)"` 区分机器）。
        3. 等我提供后，用安全标准输入方式配置 `relay-config --away-only --away-idle 60 --auto-on-stop --approve` 与 `inbox-config --poll-seconds 6 --allow-new-sessions --approve`，最后执行 `notify-test` 验证连通。
        """
    }

    private var cliSetupSnippet: String {
        """
        # 1) 登录企业身份（供轮询卡片回复换取 Power Automate 令牌）
        az login

        # 2) 复制交互卡片 Workflows Webhook URL 到剪贴板后执行：
        pbpaste | python3 ~/local-learning-runtime/tools/llr.py relay-config \\
          --webhook-stdin --env-id "<ENV_ID>" --flow-id "<FLOW_ID>" \\
          --machine-name "\(machineName)" --away-only --away-idle 60 --auto-on-stop --approve

        # 3) （可选）复制聊天读取 Reader Webhook URL 到剪贴板后执行，开启手机主动发令：
        pbpaste | python3 ~/local-learning-runtime/tools/llr.py inbox-config \\
          --reader-stdin --machine-name "\(machineName)" --poll-seconds 6 --allow-new-sessions --approve

        # 4) 发送测试消息验证连通
        python3 ~/local-learning-runtime/tools/llr.py notify-test
        """
    }

    var body: some View {
        let host = vm.snapshot?.host
        let connected = host?.isTeamsConnected ?? false
        let configured = host?.isTeamsConfigured ?? false
        let pausedPrivateIP = host?.isTeamsPausedPrivateIP ?? false
        let allowPrivateIP = host?.isTeamsAllowPrivateNetwork ?? false
        let hasPublicIP = host?.hasPublicIP ?? true
        let localIP = host?.teams_local_ip ?? "路由器内网"
        let relayOn = host?.isRelayEnabled ?? false
        let relayConfigured = host?.isRelayConfigured ?? false
        let inboxOn = host?.teams_inbox ?? false
        let inboxConfigured = host?.isInboxConfigured ?? false
        let notifyOn = host?.isNotifyEnabled ?? false
        let notifyConfigured = host?.isNotifyConfigured ?? false
        let awayIdle = host?.teams_away_idle_seconds ?? 60
        let pollSec = host?.teams_poll_seconds ?? 8

        let statusTitle: String = {
            if pausedPrivateIP {
                return "内网无公网 IP · 已自动关闭 (\(machineName))"
            }
            if connected && !hasPublicIP && allowPrivateIP {
                return "本机已强制开启（内网环境）· \(machineName)"
            }
            return connected ? "本机已打通 · \(machineName)" : "本机尚未打通 · \(machineName)"
        }()

        let statusSummary: String = {
            if pausedPrivateIP {
                return "因为你的 Mac 在家里/路由器内网里没有公网 IP（当前 \(localIP)），手机在 Teams 发消息时微软云端无法主动推送到电脑，只能靠本机每隔 \(pollSec)s 短连接反向轮询 Power Platform。该接口强制走企业 VPN（Global Secure Access）Private 隧道，全天空转会新建上万次隧道连接，叠加晚高峰或大流量下载时极易触发单隧道流上限与队头阻塞导致 VPN 断连，因此已自动关闭全部 Teams 消息功能（已保存的本机密钥配置完整保留）。"
            }
            if connected && !hasPublicIP && allowPrivateIP {
                return "当前本机处于路由器内网（\(localIP)，无公网 IP），已手动绕过内网保护强制开启 Teams 远程接力。回到电脑前办公时建议恢复内网自动关闭，避免后台轮询持续占用企业 VPN Private 隧道导致断连。"
            }
            if connected {
                return "离开电脑或锁屏时，任务完成与关键决策会自动推送到手机 Teams，手机回复即可直接续跑原会话；在电脑前敲字时自动静默免打扰。"
            }
            return "打通后，离开电脑时可在手机 Teams 接收交互卡片、点选决策或主动发消息遥控本机 VS Code / Codex 会话。"
        }()

        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                LiquidCapsuleButton(
                    title: "返回概览",
                    systemImage: "chevron.left",
                    disabled: false,
                    action: { vm.showList(.overview) }
                )
                Spacer()
                Text("Teams 远程接力")
                    .font(.headline)
            }

            ScrollView(.vertical, showsIndicators: false) {
                VStack(alignment: .leading, spacing: 10) {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 6) {
                            Circle()
                                .fill(connected ? GlassPalette.onlineDot : GlassPalette.standbyDot)
                                .frame(width: 7, height: 7)
                                .shadow(color: connected ? GlassPalette.onlineDot.opacity(0.6) : .clear, radius: 3)
                            Text(statusTitle)
                                .font(.system(size: 13, weight: .semibold))
                                .foregroundColor(GlassPalette.primaryLabel)
                                .lineLimit(1)
                            Spacer()
                            if !hasPublicIP, let ip = host?.teams_local_ip, !ip.isEmpty {
                                Text("内网 \(ip)")
                                    .font(.system(size: 9.5, weight: .medium, design: .monospaced))
                                    .foregroundColor(GlassPalette.secondaryLabel)
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 2)
                                    .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                            }
                        }

                        Text(statusSummary)
                            .font(.system(size: 11))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .fixedSize(horizontal: false, vertical: true)

                        Rectangle()
                            .fill(Color.white.opacity(colorScheme == .dark ? 0.10 : 0.45))
                            .frame(height: 0.6)

                        channelRow(
                            title: "双向交互卡片 (relay-config)",
                            enabled: relayOn,
                            detail: relayOn
                                ? ((host?.teams_away_only ?? false)
                                    ? "已启用 · 离席 \(awayIdle)s 或锁屏时推送，在岗自动静默"
                                    : "已启用 · 回合完成或待决策时推送 Adaptive Card")
                                : (pausedPrivateIP && relayConfigured
                                    ? "已随内网无公网 IP 自动关闭 · 原配置已保留（离席 \(awayIdle)s 推送）"
                                    : "未配置 · 支持手机点选按钮或输入文字直接续跑原会话")
                        )
                        channelRow(
                            title: "手机主动发令收件箱 (inbox-config)",
                            enabled: inboxOn,
                            detail: inboxOn
                                ? "已启用 · 每 \(pollSec)s 轮询，支持发 @\(machineName) #会话号 指令 或 /new"
                                : (pausedPrivateIP && inboxConfigured
                                    ? "已随内网无公网 IP 自动关闭 · 停止每 \(pollSec)s 短连接轮询以保护企业 VPN 隧道"
                                    : "未配置 · 无需等电脑先发卡片，随时从手机发消息唤醒会话")
                        )
                        channelRow(
                            title: "单向完成通知 (notify-config)",
                            enabled: notifyOn,
                            detail: notifyOn
                                ? "已启用 · 长任务完成摘要提醒"
                                : (pausedPrivateIP && notifyConfigured
                                    ? "已随内网无公网 IP 自动关闭 · 原配置已保留"
                                    : "可选 · 仅单向推送任务完成通知")
                        )

                        if configured && !hasPublicIP {
                            HStack(spacing: 8) {
                                LiquidCapsuleButton(
                                    title: pausedPrivateIP ? "外出时临时强制开启" : "恢复内网自动关闭",
                                    systemImage: pausedPrivateIP ? "play.fill" : "pause.fill",
                                    disabled: vm.isBusyAction,
                                    action: { vm.setTeamsAllowPrivateNetwork(allowed: pausedPrivateIP) }
                                )
                                Text(pausedPrivateIP ? "离席外出需手机远控时可临时打开" : "在电脑前建议关闭以保护 VPN 稳定")
                                    .font(.system(size: 10))
                                    .foregroundColor(GlassPalette.tertiaryLabel)
                                    .lineLimit(1)
                                Spacer(minLength: 0)
                            }
                            .padding(.top, 2)
                        }
                    }
                    .padding(12)
                    .liquidDroplet(cornerRadius: 16, emphasized: connected, activeRim: connected, interactiveHover: false)

                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 5) {
                            Image(systemName: "laptopcomputer.and.iphone")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundColor(GlassPalette.secondaryLabel)
                            Text(configured ? "如何在另一台新 Mac 上打通" : "如何打通本机 Teams 远程接力")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundColor(GlassPalette.primaryLabel)
                            Spacer()
                        }

                        stepItem(
                            num: "1",
                            title: "已有另一台打通的 Mac？可直接共用同一套流程",
                            body: "多台 Mac 无需重复创建 Power Automate 流程：直接复用同一套 Workflows Webhook URL、ENV_ID 和 FLOW_ID，把 --machine-name 设为新机器名即可自动按机器隔离路由。"
                        )
                        stepItem(
                            num: "2",
                            title: "首次从零创建：配置 Teams Workflows + az login",
                            body: "终端运行 az login；在 Teams 打开 Workflows 新建「收到 Webhook 请求 → 发送卡片并等待回复（发给自己）」，复制生成的 Webhook URL 及地址栏里的 environments/<ENV_ID>/flows/<FLOW_ID>（如需手机主动发令，再建一个读取聊天最新消息返回 JSON 的 Reader 流程）。"
                        )
                        stepItem(
                            num: "3",
                            title: "写入本机私密配置（绿点自动亮起）",
                            body: "点击下方按钮复制提示词发给 VS Code Copilot / Codex 让 Agent 引导代配，或复制命令模板在终端通过 pbpaste 写入（密钥仅以 0600 权限保存在 ~/.local-learning-runtime/，不进 Git 与终端历史）。"
                        )

                        HStack(spacing: 7) {
                            LiquidCapsuleButton(
                                title: "复制提示词让 Agent 代配",
                                systemImage: "sparkles",
                                disabled: false,
                                action: {
                                    vm.copyText(agentSetupPrompt, toast: "已复制配网提示词，可直接粘贴给新机器的 Agent")
                                }
                            )
                            LiquidCapsuleButton(
                                title: "复制终端配置命令",
                                systemImage: "terminal",
                                disabled: false,
                                action: {
                                    vm.copyText(cliSetupSnippet, toast: "已复制终端配置命令模板到剪贴板")
                                }
                            )
                            Spacer(minLength: 0)
                        }
                        .padding(.top, 2)
                    }
                    .padding(12)
                    .liquidDroplet(cornerRadius: 16, interactiveHover: false)
                }
                .padding(.vertical, 2)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private func channelRow(title: String, enabled: Bool, detail: String) -> some View {
        HStack(alignment: .top, spacing: 7) {
            Circle()
                .fill(enabled ? GlassPalette.onlineDot : GlassPalette.standbyDot)
                .frame(width: 6, height: 6)
                .padding(.top, 4.5)
            VStack(alignment: .leading, spacing: 1.5) {
                Text(title)
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundColor(GlassPalette.primaryLabel)
                Text(detail)
                    .font(.system(size: 10))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 0)
        }
    }

    private func stepItem(num: String, title: String, body: String) -> some View {
        HStack(alignment: .top, spacing: 7.5) {
            Text(num)
                .font(.system(size: 10, weight: .bold, design: .rounded))
                .foregroundColor(GlassPalette.primaryLabel)
                .frame(width: 17, height: 17)
                .background(Circle().fill(GlassPalette.microCapsuleFill(colorScheme)))
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundColor(GlassPalette.primaryLabel)
                Text(body)
                    .font(.system(size: 10))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

struct AutoDreamGuideView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var vm: DashboardViewModel

    private static let moonLitColor = Color(red: 0.96, green: 0.72, blue: 0.16)

    private var intervalLabel: String {
        let secs = vm.snapshot?.host.dream_interval_seconds ?? 43200
        if secs >= 3600 {
            let hours = secs / 3600
            let mins = (secs % 3600) / 60
            return mins > 0 ? "\(hours) 小时 \(mins) 分" : "\(hours) 小时"
        }
        return "\(max(1, secs / 60)) 分钟"
    }

    private var cliEnableSnippet: String {
        let ws = vm.snapshot?.primary_workspace ?? "<workspace_id>"
        return """
        # 开启空闲自动整理（Host 空闲 10 分钟休眠前自动执行，0 模型调用）
        "$HOME/.local/share/noomesh/venv/bin/llr" authorize-local \\
          --workspace "\(ws)" --auto-dream-source --approve

        # 手动立即执行一次离线整理
        "$HOME/.local/share/noomesh/venv/bin/llr" dream-pass \\
          --workspace "\(ws)" --apply --approve
        """
    }

    var body: some View {
        let host = vm.snapshot?.host
        let enabled = host?.auto_dream ?? false
        let lastAgo = host?.last_dream_ago ?? "尚无记录"
        let workspaces = host?.authorized_workspaces ?? []

        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                LiquidCapsuleButton(
                    title: "返回概览",
                    systemImage: "chevron.left",
                    disabled: false,
                    action: { vm.showList(.overview) }
                )
                Spacer()
                Text("空闲自动整理")
                    .font(.headline)
            }

            ScrollView(.vertical, showsIndicators: false) {
                VStack(alignment: .leading, spacing: 10) {
                    VStack(alignment: .leading, spacing: 9) {
                        HStack(spacing: 7) {
                            Image(systemName: enabled ? "moon.fill" : "moon")
                                .font(.system(size: 13, weight: .semibold))
                                .foregroundColor(enabled ? Self.moonLitColor : GlassPalette.secondaryLabel)
                                .shadow(
                                    color: enabled ? Self.moonLitColor.opacity(0.45) : .clear,
                                    radius: 3
                                )
                            Text(enabled ? "已开启 · 🌙 已点亮" : "未开启 · 灰色月亮状态")
                                .font(.system(size: 13, weight: .semibold))
                                .foregroundColor(GlassPalette.primaryLabel)
                            Spacer()
                        }

                        Text(
                            enabled
                                ? "Host 空闲满 10 分钟休眠前会自动运行一次零模型离线巡检：为软漂移源码锚点刷新哈希、清理主题死链，并同步排查耗时账本。"
                                : "开启后，Host 空闲休眠前会自动做零模型离线巡检与源码锚点刷新，让经验库随代码演进保持新鲜不腐烂。"
                        )
                        .font(.system(size: 11))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .fixedSize(horizontal: false, vertical: true)

                        Rectangle()
                            .fill(Color.white.opacity(colorScheme == .dark ? 0.10 : 0.45))
                            .frame(height: 0.6)

                        infoRow(title: "巡检冷却间隔", value: intervalLabel)
                        infoRow(title: "最近一次整理", value: lastAgo)
                        infoRow(
                            title: "生效工作区",
                            value: workspaces.isEmpty ? "暂无已授权工作区" : workspaces.joined(separator: " · ")
                        )

                        HStack(spacing: 8) {
                            LiquidCapsuleButton(
                                title: enabled ? "关闭自动整理" : "一键点亮开启",
                                systemImage: enabled ? "moon" : "moon.fill",
                                disabled: vm.isBusyAction,
                                action: { vm.setAutoDream(enabled: !enabled) }
                            )
                            LiquidCapsuleButton(
                                title: "立即整理一次",
                                systemImage: "arrow.triangle.2.circlepath",
                                disabled: vm.isBusyAction,
                                action: { vm.runDreamPass() }
                            )
                            if let ws = vm.snapshot?.primary_workspace, !ws.isEmpty {
                                LiquidCapsuleButton(
                                    title: "体检经验库",
                                    systemImage: "heart.text.square",
                                    disabled: vm.isBusyAction,
                                    action: { vm.reconcileDpoNow(workspace: ws) }
                                )
                            }
                            Spacer()
                        }
                        .padding(.top, 2)
                    }
                    .padding(12)
                    .liquidDroplet(cornerRadius: 14)

                    VStack(alignment: .leading, spacing: 8) {
                        Text("空闲自动整理会做什么（0 模型调用）")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundColor(GlassPalette.primaryLabel)
                        bulletRow(num: "1", title: "软漂移源码自动重锚定",
                                  body: "当锚定文件改了无关代码但关键符号仍在（SOFT_DRIFT），自动刷新 SHA256 防止误判过期。")
                        bulletRow(num: "2", title: "L1 主题死链与膨胀巡检",
                                  body: "清理已删除或废弃节点的引用，保持渐进式 L0~L3 上下文干净紧凑。")
                        bulletRow(num: "3", title: "排障翻盘与耗时账本同步",
                                  body: "汇总近期 fail → pass 排障记录并结算 Hook 排查时间统计。")
                        bulletRow(num: "4", title: "仓库理解三支柱自动进化（图谱、实证与 PR 评审对照）",
                                  body: "自动同步源码图谱与模块架构先验、验活/淘汰过时评审对照、拉取新合入 PR 与自提 PR 返工，并将零误报高频反模式草拟为待审硬门禁。")
                    }
                    .padding(12)
                    .liquidDroplet(cornerRadius: 14)

                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text("CLI 命令行开关")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundColor(GlassPalette.primaryLabel)
                            Spacer()
                            LiquidCapsuleButton(
                                title: "复制命令",
                                systemImage: "doc.on.doc",
                                disabled: false,
                                action: { vm.copyText(cliEnableSnippet, toast: "已复制空闲自动整理 CLI 命令") }
                            )
                        }
                        Text(cliEnableSnippet)
                            .font(.system(size: 9.5, design: .monospaced))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .textSelection(.enabled)
                            .padding(8)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .fill(GlassPalette.microCapsuleFill(colorScheme))
                            )
                    }
                    .padding(12)
                    .liquidDroplet(cornerRadius: 14)
                }
            }
        }
    }

    private func infoRow(title: String, value: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(title)
                .font(.system(size: 10.5, weight: .medium))
                .foregroundColor(GlassPalette.secondaryLabel)
            Spacer()
            Text(value)
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundColor(GlassPalette.primaryLabel)
                .multilineTextAlignment(.trailing)
        }
    }

    private func bulletRow(num: String, title: String, body: String) -> some View {
        HStack(alignment: .top, spacing: 7.5) {
            Text(num)
                .font(.system(size: 10, weight: .bold, design: .rounded))
                .foregroundColor(GlassPalette.primaryLabel)
                .frame(width: 17, height: 17)
                .background(Circle().fill(GlassPalette.microCapsuleFill(colorScheme)))
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundColor(GlassPalette.primaryLabel)
                Text(body)
                    .font(.system(size: 10))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

struct WorkspaceDropAddCard: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovering = false
    @State private var isDropTargeted = false
    let disabled: Bool
    let onPickFolder: () -> Void
    let onDropProviders: ([NSItemProvider]) -> Bool

    private static let litFolderColor = Color(red: 0.22, green: 0.68, blue: 0.98)

    var body: some View {
        let active = isDropTargeted || (isHovering && !disabled)
        Button(action: onPickFolder) {
            HStack(spacing: 10) {
                ZStack {
                    Circle()
                        .fill(
                            isDropTargeted
                                ? Self.litFolderColor.opacity(colorScheme == .dark ? 0.26 : 0.18)
                                : GlassPalette.microCapsuleFill(colorScheme)
                        )
                        .frame(width: 32, height: 32)
                    Image(systemName: isDropTargeted ? "folder.fill.badge.plus" : "folder.badge.plus")
                        .font(.system(size: 13.5, weight: .semibold))
                        .foregroundColor(isDropTargeted ? Self.litFolderColor : GlassPalette.primaryLabel)
                }

                VStack(alignment: .leading, spacing: 2) {
                    Text(isDropTargeted ? "松开鼠标即可接入工作区" : "添加工作区")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundColor(GlassPalette.primaryLabel)
                    Text("拖入文件夹或点击添加，聊天只会关联已接入的工作区")
                        .font(.system(size: 10))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .lineLimit(2)
                }

                Spacer(minLength: 4)

                Image(systemName: "plus.circle.fill")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundColor(active ? Self.litFolderColor : GlassPalette.tertiaryLabel)
            }
            .padding(11.5)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .fill(
                        isDropTargeted
                            ? AnyShapeStyle(Self.litFolderColor.opacity(colorScheme == .dark ? 0.18 : 0.12))
                            : AnyShapeStyle(GlassPalette.bodyGradient(colorScheme, emphasized: active))
                    )
            )
            .overlay(
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .strokeBorder(
                        isDropTargeted ? Self.litFolderColor : GlassPalette.secondaryLabel.opacity(active ? 0.55 : 0.32),
                        style: StrokeStyle(lineWidth: isDropTargeted ? 1.3 : 1.0, dash: [5, 3.5])
                    )
            )
            .contentShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
            .scaleEffect(isDropTargeted ? 1.012 : 1.0)
            .animation(.easeOut(duration: 0.14), value: isDropTargeted)
        }
        .buttonStyle(.plain)
        .disabled(disabled)
        .opacity(disabled ? 0.55 : 1.0)
        .onHover { isHovering = $0 }
        .onDrop(of: [.fileURL], isTargeted: $isDropTargeted, perform: onDropProviders)
        .help("拖入文件夹或点击选择目录以添加新工作区")
    }
}

struct WorkspaceListView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var vm: DashboardViewModel
    @State private var pendingRemoveWorkspaceId: String? = nil

    static let litFolderColor = Color(red: 0.22, green: 0.68, blue: 0.98)

    private func stackDisplayLabel(_ item: WorkspaceSummaryItem) -> String {
        if let label = item.stack_label, !label.isEmpty {
            return label
        }
        switch item.platform.lowercased() {
        case "android": return "Android"
        case "ios": return "iOS"
        default: return "通用"
        }
    }

    var body: some View {
        let workspaces = vm.snapshot?.resolvedWorkspaces ?? []

        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                LiquidCapsuleButton(
                    title: "返回概览",
                    systemImage: "chevron.left",
                    disabled: false,
                    action: { vm.showList(.overview) }
                )
                Spacer()
                if !(vm.snapshot?.autonomous_learning?.workspace_evolutions ?? []).isEmpty {
                    LiquidCapsuleButton(
                        title: "全部进化",
                        systemImage: "arrow.triangle.2.circlepath",
                        disabled: vm.isBusyAction,
                        action: { vm.evolveAllWorkspacesNow() }
                    )
                }
                Text("工作区 (\(workspaces.count))")
                    .font(.headline)
            }

            ScrollView(.vertical, showsIndicators: false) {
                VStack(alignment: .leading, spacing: 8.5) {
                    if workspaces.isEmpty {
                        VStack(spacing: 7) {
                            Image(systemName: "folder.badge.plus")
                                .font(.system(size: 24, weight: .light))
                                .foregroundColor(GlassPalette.tertiaryLabel)
                            Text("尚未接入本地工作区")
                                .font(.system(size: 12, weight: .medium))
                                .foregroundColor(GlassPalette.primaryLabel)
                            Text("将项目文件夹拖入下方区域，或点击添加工作区。")
                                .font(.system(size: 10.5))
                                .foregroundColor(GlassPalette.secondaryLabel)
                                .multilineTextAlignment(.center)
                                .padding(.horizontal, 18)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 22)
                    } else {
                        ForEach(workspaces) { item in
                            workspaceCard(item)
                        }
                    }

                    WorkspaceDropAddCard(
                        disabled: vm.isBusyAction,
                        onPickFolder: { vm.pickAndAddWorkspaces() },
                        onDropProviders: { providers in vm.handleWorkspaceDrop(providers) }
                    )
                    .padding(.top, 2)
                }
                .padding(.vertical, 2)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private func workspaceCard(_ item: WorkspaceSummaryItem) -> some View {
        let isHealthy = item.exists && item.authorized
        let isConfirmingRemove = pendingRemoveWorkspaceId == item.id
        return VStack(alignment: .leading, spacing: 6.5) {
            HStack(spacing: 6.5) {
                Image(systemName: item.exists ? "folder.fill" : "folder.badge.questionmark")
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundColor(
                        isHealthy
                            ? Self.litFolderColor
                            : (item.exists ? GlassPalette.secondaryLabel : Color(nsColor: .systemOrange))
                    )
                    .shadow(color: isHealthy ? Self.litFolderColor.opacity(0.42) : .clear, radius: 2.5)

                Text(item.id)
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundColor(GlassPalette.primaryLabel)
                    .lineLimit(1)

                Text(stackDisplayLabel(item))
                    .font(.system(size: 9.5, weight: .medium))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 1.5)
                    .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                    .overlay(
                        Capsule()
                            .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.5)
                    )

                if item.auto_discovered == true {
                    Text("自动点亮")
                        .font(.system(size: 9, weight: .medium))
                        .foregroundColor(Self.litFolderColor)
                        .padding(.horizontal, 5.5)
                        .padding(.vertical, 1.5)
                        .background(Capsule().fill(Self.litFolderColor.opacity(colorScheme == .dark ? 0.16 : 0.11)))
                }

                if item.open_sessions > 0 {
                    HStack(spacing: 3.5) {
                        Circle()
                            .fill(GlassPalette.onlineDot)
                            .frame(width: 5.5, height: 5.5)
                        Text("会话 ×\(item.open_sessions)")
                            .font(.system(size: 9.5, weight: .medium))
                            .foregroundColor(GlassPalette.primaryLabel)
                    }
                    .padding(.horizontal, 6)
                    .padding(.vertical, 1.5)
                    .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                } else if item.is_primary {
                    Text("主工作区")
                        .font(.system(size: 9.5, weight: .medium))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 1.5)
                        .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                }

                Spacer(minLength: 4)

                if !item.root.isEmpty {
                    Button(action: {
                        vm.copyText(item.root, toast: "已复制工作区路径")
                    }) {
                        Image(systemName: "doc.on.doc")
                            .font(.system(size: 10, weight: .medium))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .frame(width: 22, height: 22)
                            .background(Circle().fill(GlassPalette.microCapsuleFill(colorScheme)))
                    }
                    .buttonStyle(.plain)
                    .help("复制目录路径")

                    Button(action: {
                        vm.revealWorkspaceInFinder(item.root)
                    }) {
                        Image(systemName: "arrow.up.forward.app")
                            .font(.system(size: 10, weight: .medium))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .frame(width: 22, height: 22)
                            .background(Circle().fill(GlassPalette.microCapsuleFill(colorScheme)))
                    }
                    .buttonStyle(.plain)
                    .help("在访达中定位该目录")
                }

                Button(action: {
                    withAnimation(.easeInOut(duration: 0.16)) {
                        pendingRemoveWorkspaceId = isConfirmingRemove ? nil : item.id
                    }
                }) {
                    Image(systemName: "trash")
                        .font(.system(size: 10, weight: .medium))
                        .foregroundColor(
                            isConfirmingRemove
                                ? Color(nsColor: .systemRed)
                                : GlassPalette.secondaryLabel
                        )
                        .frame(width: 22, height: 22)
                        .background(
                            Circle().fill(
                                isConfirmingRemove
                                    ? Color(nsColor: .systemRed).opacity(colorScheme == .dark ? 0.22 : 0.14)
                                    : GlassPalette.microCapsuleFill(colorScheme)
                            )
                        )
                }
                .buttonStyle(.plain)
                .disabled(vm.isBusyAction)
                .help("移除此工作区（不会删除磁盘源码，且不再自动加入）")
            }

            if !item.root.isEmpty {
                Text(abbreviateHomePath(item.root))
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
            }

            if isConfirmingRemove {
                HStack(spacing: 8) {
                    Text("移出工作区并清理其经验记录？（不会删除源码，也不再自动加入）")
                        .font(.system(size: 10))
                        .foregroundColor(Color(nsColor: .systemRed))
                        .lineLimit(2)
                    Spacer(minLength: 4)
                    Button("取消") {
                        withAnimation(.easeInOut(duration: 0.14)) {
                            pendingRemoveWorkspaceId = nil
                        }
                    }
                    .buttonStyle(.plain)
                    .font(.system(size: 10, weight: .medium))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 3.5)
                    .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))

                    Button("确认移除") {
                        let target = item.id
                        pendingRemoveWorkspaceId = nil
                        vm.removeWorkspace(target)
                    }
                    .buttonStyle(.plain)
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundColor(.white)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 3.5)
                    .background(Capsule().fill(Color(nsColor: .systemRed)))
                    .disabled(vm.isBusyAction)
                }
                .padding(.top, 2)
            } else {
                HStack(spacing: 8) {
                    if item.total_knowledge > 0 {
                        HStack(spacing: 4) {
                            Button(action: { vm.showKindDefinition("memo") }) {
                                Text("经验 \(item.memos)")
                            }
                            .buttonStyle(.plain)
                            .help("点击查看「经验」定义")
                            Text("·")
                            Button(action: { vm.showKindDefinition("claim") }) {
                                Text("实证 \(item.claims)")
                            }
                            .buttonStyle(.plain)
                            .help("点击查看「实证」定义")
                            Text("·")
                            Button(action: { vm.showKindDefinition("solution") }) {
                                Text("机器任务 \(item.solutions)")
                            }
                            .buttonStyle(.plain)
                            .help("点击查看「机器任务」定义")
                        }
                        .font(.system(size: 10))
                        .foregroundColor(GlassPalette.secondaryLabel)
                    } else {
                        Text("已接入 · 会话排障与验证后自动沉淀本地经验")
                            .font(.system(size: 10))
                            .foregroundColor(GlassPalette.tertiaryLabel)
                    }
                    Spacer()
                    Text(
                        !item.exists
                            ? "目录缺失"
                            : (item.authorized ? "已点亮生效" : "未授权")
                    )
                    .font(.system(size: 10, weight: .medium))
                    .foregroundColor(
                        !item.exists
                            ? Color(nsColor: .systemOrange)
                            : (item.authorized ? GlassPalette.onlineDot : GlassPalette.tertiaryLabel)
                    )
                }

                if item.exists && item.authorized {
                    let dpoActive = item.dpo_active ?? 0
                    let dpoStale = item.dpo_stale ?? 0
                    let pendCand = item.pending_rulepack_candidates ?? 0
                    let collectorOn = item.pr_collector_enabled ?? false
                    let autoLearnOn = item.atlas_auto_learn_enabled ?? false
                    let autoDreamOn = vm.snapshot?.host.auto_dream ?? false
                    let collectorPaused = collectorOn && !autoDreamOn
                    HStack(spacing: 6) {
                        if dpoActive > 0 || dpoStale > 0 || pendCand > 0 {
                            Text(
                                "PR 经验 \(dpoActive)"
                                + (dpoStale > 0 ? " · 已过期 \(dpoStale)" : "")
                                + (pendCand > 0 ? " · 待审门禁 \(pendCand)" : "")
                            )
                            .font(.system(size: 9.5, weight: .medium))
                            .foregroundColor(pendCand > 0 ? .orange : GlassPalette.secondaryLabel)
                            .lineLimit(1)
                        } else {
                            Text("PR 评审经验")
                                .font(.system(size: 9.5))
                                .foregroundColor(GlassPalette.tertiaryLabel)
                        }
                        Spacer(minLength: 4)
                        Button(action: {
                            vm.toggleAtlasAutoLearn(workspace: item.id, enable: !autoLearnOn)
                        }) {
                            HStack(spacing: 3) {
                                Circle()
                                    .fill(autoLearnOn ? GlassPalette.onlineDot : GlassPalette.standbyDot)
                                    .frame(width: 5, height: 5)
                                Text(autoLearnOn ? "自动学习: 开" : "自动学习: 关")
                                    .font(.system(size: 9.5, weight: .medium))
                            }
                            .foregroundColor(autoLearnOn ? GlassPalette.primaryLabel : GlassPalette.secondaryLabel)
                            .padding(.horizontal, 6.5)
                            .padding(.vertical, 2.5)
                            .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                        }
                        .buttonStyle(.plain)
                        .disabled(vm.isBusyAction)
                        .help(autoLearnOn ? "点击关闭该工作区周期表自动学习" : "点击开启该工作区周期表自动学习（会话补课 + 空闲进化）")

                        Button(action: {
                            if collectorPaused {
                                vm.showList(.dream)
                            } else {
                                vm.togglePrCollector(workspace: item.id, enable: !collectorOn)
                            }
                        }) {
                            HStack(spacing: 3.5) {
                                Circle()
                                    .fill(
                                        collectorPaused
                                            ? Color.orange
                                            : (collectorOn ? GlassPalette.onlineDot : GlassPalette.standbyDot)
                                    )
                                    .frame(width: 5.5, height: 5.5)
                                Text(
                                    collectorPaused
                                        ? "采集暂停(未点亮🌙)"
                                        : (collectorOn ? "自动采集 PR: 开" : "自动采集 PR: 关")
                                )
                                .font(.system(size: 9.5, weight: .medium))
                            }
                            .foregroundColor(collectorPaused ? .orange : (collectorOn ? GlassPalette.primaryLabel : GlassPalette.secondaryLabel))
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2.5)
                            .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                        }
                        .buttonStyle(.plain)
                        .disabled(vm.isBusyAction)
                        .help(
                            collectorPaused
                                ? "PR 采集器已注册，但空闲自动整理未开启 · 点击前往一键点亮 🌙"
                                : (collectorOn ? "点击关闭后台自动拉取新合入 PR 沉淀评审对照" : "点击授权开启后台无人值守增量采集 PR 经验")
                        )

                        Button(action: {
                            vm.openRepoAtlasPage(workspace: item.id)
                        }) {
                            Text("图谱 ↗")
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundColor(.accentColor)
                                .padding(.horizontal, 6.5)
                                .padding(.vertical, 2.5)
                                .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                        }
                        .buttonStyle(.plain)
                        .disabled(vm.isBusyAction)
                        .help("在浏览器中打开该仓库的完整知识架构图谱（周期表 + 模块依赖图 + 抽象主法则 + PR 对照验收）")

                        Button(action: {
                            vm.evolveWorkspaceNow(workspace: item.id)
                        }) {
                            Text("增量进化")
                                .font(.system(size: 9.5, weight: .semibold))
                                .foregroundColor(GlassPalette.onlineDot)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2.5)
                                .background(Capsule().fill(GlassPalette.onlineDot.opacity(colorScheme == .dark ? 0.18 : 0.11)))
                        }
                        .buttonStyle(.plain)
                        .disabled(vm.isBusyAction)
                        .help("对该仓库运行 llr repo-loop evolve --approve（学新 PR + 零误报剪枝 + 刷新离线图谱）")

                        Button(action: {
                            vm.runPrCollectorNow(workspace: item.id)
                        }) {
                            Text("立即拉取")
                                .font(.system(size: 9.5, weight: .medium))
                                .foregroundColor(.accentColor)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2.5)
                                .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                        }
                        .buttonStyle(.plain)
                        .disabled(vm.isBusyAction)
                        .help("立即增量拉取该仓库最新合入 PR 并沉淀改前/改后代码对照")
                    }
                    .padding(.top, 2)
                }
            }
        }
        .padding(11.5)
        .liquidDroplet(cornerRadius: 14, emphasized: item.is_primary, activeRim: item.open_sessions > 0)
    }
}

struct AutonomousLearningView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var vm: DashboardViewModel

    var body: some View {
        let auto = vm.snapshot?.autonomous_learning
        let primaryWs = vm.snapshot?.primary_workspace ?? ""

        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                LiquidCapsuleButton(
                    title: "返回概览",
                    systemImage: "chevron.left",
                    disabled: false,
                    action: { vm.showList(.overview) }
                )
                Spacer()
                Text("自主项目经验")
                    .font(.headline)
            }

            ScrollView(.vertical, showsIndicators: false) {
                VStack(alignment: .leading, spacing: 10) {
                    // 1. Weekly rework convergence + DPO health card
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Image(systemName: "chart.line.downtrend.xyaxis")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundColor(.accentColor)
                            Text("项目经验与返工收敛（近 7 天）")
                                .font(.system(size: 12.5, weight: .semibold))
                                .foregroundColor(GlassPalette.primaryLabel)
                            Spacer()
                        }

                        let activeTotal = auto?.dpo_active_total ?? 0
                        let staleTotal = auto?.dpo_stale_total ?? 0
                        let selfTotal = auto?.dpo_self_rework_total ?? 0
                        let retro7d = auto?.retrospected_prs_7d ?? 0
                        let avgRework = auto?.avg_rework_per_pr_7d ?? 0.0
                        let repeatHits = auto?.repeat_category_hits_7d ?? 0
                        let collectors = auto?.enabled_collectors_count ?? 0
                        let indexedFiles = auto?.indexed_files_total ?? 0
                        let modulePriors = auto?.module_priors_total ?? 0
                        let recent24h = auto?.recent_pairs_24h ?? 0

                        HStack(spacing: 10) {
                            metricPill(title: "有效评审对照", value: "\(activeTotal)", accent: GlassPalette.onlineDot)
                            metricPill(title: "模块架构先验", value: "\(modulePriors)", accent: .accentColor)
                            metricPill(
                                title: "7d 均返工/PR",
                                value: retro7d > 0 ? String(format: "%.1f", avgRework) : "—",
                                accent: (retro7d > 0 && avgRework <= 1.0) ? GlassPalette.onlineDot : .orange
                            )
                        }

                        Text(
                            "三支柱：读代码 \(indexedFiles) 文件 / \(modulePriors) 模块先验 · 评审对照 24h +\(recent24h)（已过期 \(staleTotal) · 自返工 \(selfTotal)）· 已启采集 \(collectors) 仓 · 7d 复盘 \(retro7d) PR（复发 \(repeatHits)）"
                        )
                        .font(.system(size: 10.5))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .fixedSize(horizontal: false, vertical: true)

                        let autoLearnOn = auto?.auto_learn_enabled ?? false
                        HStack(spacing: 6) {
                            LiquidCapsuleButton(
                                title: autoLearnOn ? "自动学习: 开" : "自动学习: 关",
                                systemImage: autoLearnOn ? "bolt.circle.fill" : "bolt.circle",
                                disabled: vm.isBusyAction,
                                action: { vm.toggleAllAtlasAutoLearn(enable: !autoLearnOn) }
                            )
                            if !(auto?.workspace_evolutions ?? []).isEmpty {
                                LiquidCapsuleButton(
                                    title: "全部进化",
                                    systemImage: "arrow.triangle.2.circlepath",
                                    disabled: vm.isBusyAction,
                                    action: { vm.evolveAllWorkspacesNow() }
                                )
                            } else if !primaryWs.isEmpty {
                                LiquidCapsuleButton(
                                    title: "架构图谱 ↗",
                                    systemImage: "map",
                                    disabled: vm.isBusyAction,
                                    action: { vm.openRepoAtlasPage(workspace: primaryWs) }
                                )
                            }
                            LiquidCapsuleButton(
                                title: "管理工作区",
                                systemImage: "folder.badge.gearshape",
                                disabled: false,
                                action: { vm.showList(.workspaces) }
                            )
                            Spacer(minLength: 0)
                        }
                    }
                    .padding(12)
                    .liquidDroplet(cornerRadius: 14, emphasized: true)

                    // 1a. Per-workspace V6 Knowledge Atlas & One-Click Incremental Evolution
                    if let evos = auto?.workspace_evolutions, !evos.isEmpty {
                        VStack(alignment: .leading, spacing: 8) {
                            VStack(alignment: .leading, spacing: 4) {
                                HStack(spacing: 6) {
                                    Image(systemName: "brain.head.profile")
                                        .font(.system(size: 12, weight: .semibold))
                                        .foregroundColor(.accentColor)
                                    Text("知识图谱与增量进化")
                                        .font(.system(size: 12.5, weight: .semibold))
                                        .foregroundColor(GlassPalette.primaryLabel)
                                    Spacer(minLength: 4)
                                    Button {
                                        vm.evolveAllWorkspacesNow()
                                    } label: {
                                        HStack(spacing: 3) {
                                            Image(systemName: "arrow.triangle.2.circlepath")
                                                .font(.system(size: 9, weight: .semibold))
                                            Text("全部进化")
                                                .font(.system(size: 10, weight: .semibold))
                                        }
                                        .foregroundColor(.white)
                                        .padding(.horizontal, 8)
                                        .padding(.vertical, 3.5)
                                        .background(Capsule().fill(Color.accentColor))
                                    }
                                    .buttonStyle(.plain)
                                    .disabled(vm.isBusyAction)
                                    .help("对以下全部仓库一键运行 repo-loop evolve（吸收新 PR、零误报剪枝并刷新离线图谱）")
                                }
                                if let pTotal = auto?.principles_total, pTotal > 0 {
                                    Text("抽象主法则 \(auto?.runtime_principles_total ?? 0)/\(pTotal) 已实证 · 已归并 \(auto?.consolidated_fragments_total ?? 0) 条 PR 碎片")
                                        .font(.system(size: 10, weight: .medium))
                                        .foregroundColor(GlassPalette.onlineDot)
                                }
                            }

                            ForEach(evos) { ev in
                                VStack(alignment: .leading, spacing: 5) {
                                    HStack(spacing: 6) {
                                        Text(ev.workspace)
                                            .font(.system(size: 11, weight: .semibold))
                                            .foregroundColor(GlassPalette.primaryLabel)
                                            .lineLimit(1)
                                        Spacer(minLength: 4)
                                        if let score = ev.convergence_score {
                                            Text("收敛 \(String(format: "%.1f", score))%")
                                                .font(.system(size: 9.5, weight: .semibold))
                                                .foregroundColor(score >= 85 ? GlassPalette.onlineDot : .accentColor)
                                                .padding(.horizontal, 6)
                                                .padding(.vertical, 1.5)
                                                .background(
                                                    Capsule().fill(
                                                        (score >= 85 ? GlassPalette.onlineDot : Color.accentColor)
                                                            .opacity(colorScheme == .dark ? 0.18 : 0.11)
                                                    )
                                                )
                                        }
                                    }

                                    HStack(spacing: 6) {
                                        Button {
                                            vm.openRepoAtlasPage(workspace: ev.workspace)
                                        } label: {
                                            HStack(spacing: 2.5) {
                                                Image(systemName: "map")
                                                    .font(.system(size: 9, weight: .medium))
                                                Text("图谱 ↗")
                                                    .font(.system(size: 9.5, weight: .semibold))
                                            }
                                            .foregroundColor(.accentColor)
                                            .padding(.horizontal, 7.5)
                                            .padding(.vertical, 3)
                                            .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                                        }
                                        .buttonStyle(.plain)
                                        .disabled(vm.isBusyAction)
                                        .help("生成并在浏览器中打开 \(ev.workspace) 离线知识与主法则图谱")

                                        Button {
                                            vm.evolveWorkspaceNow(workspace: ev.workspace)
                                        } label: {
                                            HStack(spacing: 2.5) {
                                                Image(systemName: "sparkles")
                                                    .font(.system(size: 9, weight: .medium))
                                                Text("增量进化")
                                                    .font(.system(size: 9.5, weight: .semibold))
                                            }
                                            .foregroundColor(GlassPalette.onlineDot)
                                            .padding(.horizontal, 7.5)
                                            .padding(.vertical, 3)
                                            .background(Capsule().fill(GlassPalette.onlineDot.opacity(colorScheme == .dark ? 0.18 : 0.11)))
                                        }
                                        .buttonStyle(.plain)
                                        .disabled(vm.isBusyAction)
                                        .help("对该仓库运行 llr repo-loop evolve --approve（学新 PR + 零误报剪枝 + 刷新图谱）")
                                        Spacer(minLength: 0)
                                    }

                                    let metricsLine: String = {
                                        var parts: [String] = []
                                        if ev.atlas_synced {
                                            parts.append("周期表 \(ev.atlas_slots_total) 格 (\(String(format: "%.0f", ev.atlas_completeness_pct))%)")
                                        }
                                        if ev.principles_count > 0 {
                                            parts.append("主法则 \(ev.runtime_principles_count)/\(ev.principles_count) 实证 · 归并 \(ev.consolidated_fragments_count) 碎片")
                                        }
                                        if let rej = ev.rejected_catch_pct, let clean = ev.merged_clean_pct {
                                            parts.append("拦截 \(String(format: "%.1f", rej))% · 零误报 \(String(format: "%.1f", clean))%")
                                        }
                                        parts.append("对照 \(ev.active_pairs) 条")
                                        return parts.joined(separator: " · ")
                                    }()
                                    Text(metricsLine)
                                        .font(.system(size: 9.5))
                                        .foregroundColor(GlassPalette.secondaryLabel)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(8.5)
                                .background(
                                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                                        .fill(GlassPalette.microCapsuleFill(colorScheme))
                                )
                            }
                        }
                        .padding(12)
                        .liquidDroplet(cornerRadius: 14)
                    }

                    // 1b. Latest harvested PR review lessons preview (1-click jump to What We Learned)
                    if let previews = auto?.recent_pairs_preview, !previews.isEmpty {
                        VStack(alignment: .leading, spacing: 8) {
                            HStack {
                                Image(systemName: "arrow.left.arrow.right.square")
                                    .font(.system(size: 12, weight: .semibold))
                                    .foregroundColor(.accentColor)
                                Text("最新学到的 PR 评审对照（24h +\(auto?.recent_pairs_24h ?? 0)）")
                                    .font(.system(size: 12.5, weight: .semibold))
                                    .foregroundColor(GlassPalette.primaryLabel)
                                Spacer()
                                Button("全部明细 →") {
                                    vm.openLearning(workspace: previews.first?.workspace)
                                }
                                .buttonStyle(.plain)
                                .font(.system(size: 10.5, weight: .semibold))
                                .foregroundColor(.accentColor)
                            }

                            ForEach(previews) { item in
                                Button {
                                    vm.openLearning(workspace: item.workspace)
                                } label: {
                                    VStack(alignment: .leading, spacing: 3) {
                                        HStack(spacing: 5) {
                                            Text(item.workspace)
                                                .font(.system(size: 9.5, weight: .semibold))
                                                .foregroundColor(.accentColor)
                                            if !item.module_key.isEmpty {
                                                Text(item.module_key)
                                                    .font(.system(size: 9, design: .monospaced))
                                                    .foregroundColor(GlassPalette.secondaryLabel)
                                                    .lineLimit(1)
                                            }
                                            Text(item.category_label)
                                                .font(.system(size: 9))
                                                .foregroundColor(GlassPalette.secondaryLabel)
                                            Spacer()
                                            Text(item.created_ago)
                                                .font(.system(size: 9))
                                                .foregroundColor(GlassPalette.tertiaryLabel)
                                        }
                                        Text(item.summary)
                                            .font(.system(size: 10.5, weight: .medium))
                                            .foregroundColor(GlassPalette.primaryLabel)
                                            .multilineTextAlignment(.leading)
                                            .lineLimit(2)
                                    }
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(8)
                                    .background(
                                        RoundedRectangle(cornerRadius: 9, style: .continuous)
                                            .fill(GlassPalette.microCapsuleFill(colorScheme))
                                    )
                                }
                                .buttonStyle(.plain)
                            }
                        }
                        .padding(12)
                        .liquidDroplet(cornerRadius: 14)
                    }

                    // 2. Pending zero-FP rulepack promotion candidates
                    VStack(alignment: .leading, spacing: 8) {
                        let candidates = auto?.pending_candidates ?? []
                        HStack {
                            Image(systemName: "shield.lefthalf.filled.badge.checkmark")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundColor(candidates.isEmpty ? GlassPalette.secondaryLabel : .orange)
                            Text("待审硬门禁草稿 (\(auto?.pending_candidates_total ?? 0))")
                                .font(.system(size: 12.5, weight: .semibold))
                                .foregroundColor(GlassPalette.primaryLabel)
                            Spacer()
                        }

                        if candidates.isEmpty {
                            Text("当前没有待审草稿。当同一反模式在 ≥3 个独立 PR 中反复出现且通过历史零误报回测后，会自动浮现于此等待你一键批准。")
                                .font(.system(size: 10.5))
                                .foregroundColor(GlassPalette.secondaryLabel)
                                .fixedSize(horizontal: false, vertical: true)
                        } else {
                            ForEach(candidates) { cand in
                                VStack(alignment: .leading, spacing: 6) {
                                    HStack(spacing: 6) {
                                        Text(cand.workspace)
                                            .font(.system(size: 9.5, weight: .semibold))
                                            .foregroundColor(.accentColor)
                                            .padding(.horizontal, 6)
                                            .padding(.vertical, 1.5)
                                            .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                                        Text("复现 \(cand.support_pr_count) PR · 0 误报")
                                            .font(.system(size: 9.5, weight: .medium))
                                            .foregroundColor(GlassPalette.onlineDot)
                                        Spacer()
                                    }
                                    Text(cand.title)
                                        .font(.system(size: 11, weight: .medium))
                                        .foregroundColor(GlassPalette.primaryLabel)
                                        .fixedSize(horizontal: false, vertical: true)
                                    if let kind = cand.rule_kind, !kind.isEmpty {
                                        let scopeText = (cand.layer_paths ?? []).isEmpty
                                            ? "全局源码"
                                            : (cand.layer_paths ?? []).joined(separator: ", ")
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text("规则类型：\(kind) · 范围：\(scopeText)")
                                                .font(.system(size: 9.5))
                                                .foregroundColor(GlassPalette.secondaryLabel)
                                            if let pat = cand.rule_pattern, !pat.isEmpty {
                                                Text("匹配断言：\(pat)")
                                                    .font(.system(size: 9.5, design: .monospaced))
                                                    .foregroundColor(GlassPalette.primaryLabel)
                                                    .textSelection(.enabled)
                                            }
                                        }
                                        .padding(6)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .background(
                                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                                .fill(Color.black.opacity(colorScheme == .dark ? 0.22 : 0.05))
                                        )
                                    }
                                    HStack(spacing: 6) {
                                        Button("批准 WARN") {
                                            vm.approveRulepackCandidate(
                                                workspace: cand.workspace,
                                                candidateId: cand.candidate_id,
                                                specSha256: cand.spec_sha256,
                                                severity: "WARN"
                                            )
                                        }
                                        .buttonStyle(.plain)
                                        .font(.system(size: 10, weight: .semibold))
                                        .foregroundColor(.white)
                                        .padding(.horizontal, 8)
                                        .padding(.vertical, 3.5)
                                        .background(Capsule().fill(Color.accentColor))
                                        .disabled(vm.isBusyAction)

                                        Button("升格阻断 ERROR") {
                                            vm.approveRulepackCandidate(
                                                workspace: cand.workspace,
                                                candidateId: cand.candidate_id,
                                                specSha256: cand.spec_sha256,
                                                severity: "ERROR"
                                            )
                                        }
                                        .buttonStyle(.plain)
                                        .font(.system(size: 10, weight: .semibold))
                                        .foregroundColor(.orange)
                                        .padding(.horizontal, 8)
                                        .padding(.vertical, 3.5)
                                        .background(Capsule().fill(Color.orange.opacity(colorScheme == .dark ? 0.20 : 0.12)))
                                        .disabled(vm.isBusyAction)

                                        Spacer()

                                        Button("忽略") {
                                            vm.dismissRulepackCandidate(
                                                workspace: cand.workspace,
                                                candidateId: cand.candidate_id
                                            )
                                        }
                                        .buttonStyle(.plain)
                                        .font(.system(size: 10, weight: .medium))
                                        .foregroundColor(GlassPalette.secondaryLabel)
                                        .padding(.horizontal, 8)
                                        .padding(.vertical, 3.5)
                                        .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                                        .disabled(vm.isBusyAction)
                                    }
                                }
                                .padding(9)
                                .background(
                                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                                        .fill(GlassPalette.microCapsuleFill(colorScheme))
                                )
                            }
                        }
                    }
                    .padding(12)
                    .liquidDroplet(cornerRadius: 14)

                    // 3. Active watched self PRs
                    VStack(alignment: .leading, spacing: 8) {
                        let watched = auto?.watched_prs ?? []
                        HStack {
                            Image(systemName: "arrow.triangle.pull")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundColor(.accentColor)
                            Text("盯盘中的个人 PR (\(auto?.open_watched_prs_total ?? 0))")
                                .font(.system(size: 12.5, weight: .semibold))
                                .foregroundColor(GlassPalette.primaryLabel)
                            Spacer()
                        }

                        if watched.isEmpty {
                            Text("会话里创建或关联 PR 后会自动进入盯盘；合并后自动复盘返工评论，也可随时手动触发复盘。")
                                .font(.system(size: 10.5))
                                .foregroundColor(GlassPalette.secondaryLabel)
                                .fixedSize(horizontal: false, vertical: true)
                        } else {
                            ForEach(watched) { pr in
                                HStack(spacing: 8) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text("#\(pr.pr_number) · \(pr.workspace)")
                                            .font(.system(size: 11, weight: .semibold))
                                            .foregroundColor(GlassPalette.primaryLabel)
                                        Text("\(pr.repository) · 更新于 \(pr.updated_ago)")
                                            .font(.system(size: 9.5))
                                            .foregroundColor(GlassPalette.secondaryLabel)
                                            .lineLimit(1)
                                            .truncationMode(.middle)
                                    }
                                    Spacer()
                                    Button("立即复盘") {
                                        vm.retrospectSelfPrNow(
                                            workspace: pr.workspace,
                                            repository: pr.repository,
                                            prNumber: pr.pr_number
                                        )
                                    }
                                    .buttonStyle(.plain)
                                    .font(.system(size: 10, weight: .medium))
                                    .foregroundColor(.accentColor)
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 3.5)
                                    .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                                    .disabled(vm.isBusyAction)
                                }
                                .padding(8)
                                .background(
                                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                                        .fill(GlassPalette.microCapsuleFill(colorScheme))
                                )
                            }
                        }
                    }
                    .padding(12)
                    .liquidDroplet(cornerRadius: 14)
                }
            }
        }
    }

    private func metricPill(title: String, value: String, accent: Color) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title)
                .font(.system(size: 9.5))
                .foregroundColor(GlassPalette.secondaryLabel)
            Text(value)
                .font(.system(size: 14, weight: .semibold, design: .rounded))
                .foregroundColor(accent)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 9)
        .padding(.vertical, 6)
        .background(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(GlassPalette.microCapsuleFill(colorScheme))
        )
    }
}

struct DashboardPopoverView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var vm: DashboardViewModel
    @State private var isWorkspacePillDropTargeted = false

    var body: some View {
        ZStack {
            VStack(spacing: 11) {
                ZStack {
                    // Keep the originating list mounted so Back preserves its search and scroll position.
                    listContent
                        .opacity(vm.isShowingDetail ? 0 : 1)
                        .disabled(vm.isShowingDetail)
                        .allowsHitTesting(!vm.isShowingDetail)
                        .accessibilityHidden(vm.isShowingDetail)
                    if vm.isShowingDetail {
                        KnowledgeDetailView(vm: vm)
                            .transition(.move(edge: .trailing).combined(with: .opacity))
                    }
                }
                footerSection
            }
            .padding(15)

            if let kindInfo = vm.inspectedKindInfo {
                KindDefinitionOverlayView(
                    info: kindInfo,
                    onSelectKind: { vm.showKindDefinition($0) },
                    onDismiss: { vm.dismissKindDefinition() }
                )
                .zIndex(20)
            }
        }
        .environment(\.showKindDefinition, { vm.showKindDefinition($0) })
        .frame(width: DashboardPanelMetrics.width, height: vm.panelHeight)
        .background(Color.clear)
    }

    @ViewBuilder private var listContent: some View {
        switch vm.listScreen {
        case .hits:
            HitsBreakdownView(vm: vm)
                .transition(.move(edge: .trailing).combined(with: .opacity))
        case .time:
            InvestigationTimeView(vm: vm)
                .transition(.move(edge: .trailing).combined(with: .opacity))
        case .teams:
            TeamsRelayGuideView(vm: vm)
                .transition(.move(edge: .trailing).combined(with: .opacity))
        case .feishu:
            if let status = vm.snapshot?.host.feishu {
                FeishuRelayView(vm: vm, status: status)
                    .transition(.move(edge: .trailing).combined(with: .opacity))
            }
        case .dream:
            AutoDreamGuideView(vm: vm)
                .transition(.move(edge: .trailing).combined(with: .opacity))
        case .workspaces:
            WorkspaceListView(vm: vm)
                .transition(.move(edge: .trailing).combined(with: .opacity))
        case .learning:
            LearningHomeView(vm: vm)
                .transition(.move(edge: .trailing).combined(with: .opacity))
        case .autonomous:
            AutonomousLearningView(vm: vm)
                .transition(.move(edge: .trailing).combined(with: .opacity))
        case .catalog(let kind):
            KnowledgeCatalogView(vm: vm, kind: kind)
                .id(kind)
                .transition(.move(edge: .trailing).combined(with: .opacity))
        case .overview:
            VStack(spacing: 9.5) {
                headerSection
                if let snap = vm.snapshot {
                    projectExperienceHubCard(snap)
                    if let tg = snap.time_gauge {
                        HStack(spacing: 8) {
                            TokenGasGaugeCard(gauge: snap.gas_gauge, compact: true, action: { vm.openHitsBreakdown() })
                            TimeGasGaugeCard(gauge: tg, compact: true, action: { vm.showList(.time) })
                        }
                    } else {
                        TokenGasGaugeCard(gauge: snap.gas_gauge, action: { vm.openHitsBreakdown() })
                    }
                    quickKnowledgeBar(snap)
                    LiquidSegmentedBar(
                        selection: $vm.selectedTab,
                        leftTitle: "当前会话任务 (\(snap.live_sessions.count))",
                        rightTitle: "知识调用与学习 (\(snap.recent_activity.count))"
                    )

                    ScrollView(.vertical, showsIndicators: false) {
                        VStack(spacing: 8.5) {
                            if vm.selectedTab == 0 {
                                if snap.live_sessions.isEmpty {
                                    emptyState(
                                        icon: "rectangle.stack",
                                        title: "当前没有活跃 IDE 会话心跳",
                                        subtitle: "打开 VS Code 或 Codex 对话后，这里会实时展示正在执行的任务与命中的本地知识。\n首次安装完成后，请完全退出并重启 VS Code 或 Codex 进程以挂载 NooMesh（仅 Reload 窗口不会重启后台进程）。"
                                    )
                                } else {
                                    ForEach(snap.live_sessions) { sess in
                                        SessionCardView(
                                            item: sess,
                                            onSelectKnowledge: { kind, subject, ws, title in
                                                vm.openKnowledgeDetail(
                                                    kind: kind,
                                                    subject: subject,
                                                    workspace: ws,
                                                    fallbackTitle: title
                                                )
                                            }
                                        )
                                    }
                                }
                            } else {
                                if snap.recent_activity.isEmpty {
                                    emptyState(
                                        icon: "sparkles.rectangle.stack",
                                        title: "尚无本地知识调用流水",
                                        subtitle: "当 Agent 命中本地 Memo / Claim 或完成验证沉淀时，这里会实时记录。"
                                    )
                                } else {
                                    ForEach(snap.recent_activity) { act in
                                        ActivityRowView(
                                            item: act,
                                            onSelect: { kind, subject, ws, title in
                                                vm.openKnowledgeDetail(
                                                    kind: kind,
                                                    subject: subject,
                                                    workspace: ws,
                                                    fallbackTitle: title
                                                )
                                            }
                                        )
                                    }
                                }
                            }
                        }
                        .padding(.vertical, 2)
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    Spacer()
                    ProgressView("正在读取本地知识库…")
                        .font(.system(size: 12))
                    Spacer()
                }
            }
        }
    }

    private var headerSection: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 10.5) {
                ZStack {
                    Circle()
                        .fill(GlassPalette.bodyGradient(colorScheme, emphasized: true))
                        .frame(width: 34, height: 34)
                        .overlay(
                            Circle()
                                .strokeBorder(
                                    GlassPalette.specularRimGradient(colorScheme, active: true),
                                    lineWidth: 0.85
                                )
                        )
                        .shadow(
                            color: Color.black.opacity(colorScheme == .dark ? 0.25 : 0.07),
                            radius: 4, x: 0, y: 2
                        )
                    NooMeshGlyphView(size: 20.5)
                        .foregroundColor(GlassPalette.primaryLabel)
                }

                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text("NooMesh")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(GlassPalette.primaryLabel)
                        if let ws = vm.snapshot?.primary_workspace {
                            Text(ws)
                                .font(.system(size: 10, weight: .medium))
                                .lineLimit(1)
                                .truncationMode(.middle)
                                .foregroundColor(GlassPalette.secondaryLabel)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2)
                                .background(
                                    Capsule()
                                        .fill(GlassPalette.microCapsuleFill(colorScheme))
                                )
                                .overlay(
                                    Capsule()
                                        .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.55)
                                )
                        }
                    }
                    Text(vm.snapshot.map { "最近命中 \($0.last_hit_ago) · \($0.machine_name)" } ?? "本地经验运行时")
                        .font(.system(size: 10.5))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .lineLimit(1)
                }

                Spacer()
                if let host = vm.snapshot?.host {
                    let feishu = host.feishu
                    if let fs = feishu, fs.configured {
                        ServiceStatusItem(
                            symbol: "paperplane.fill", dotColor: fs.dotColor,
                            label: "飞书 · \(fs.label)", action: { vm.showList(.feishu) }
                        )
                        .help("配对飞书机器人，直接与本机 Codex 聊天或切换到已有项目会话")
                    } else {
                        Menu {
                            if feishu != nil {
                                Button("飞书机器人连接…") { vm.showList(.feishu) }
                            }
                            Button(host.isTeamsPausedPrivateIP ? "Teams 远程接力（内网已暂停）…" : "Teams 远程接力…") {
                                vm.showList(.teams)
                            }
                        } label: {
                            HStack(spacing: 4) {
                                Circle()
                                    .fill(host.isTeamsConnected ? GlassPalette.onlineDot : (host.isTeamsPausedPrivateIP ? Color.orange : GlassPalette.standbyDot))
                                    .frame(width: 5.5, height: 5.5)
                                Image(systemName: "antenna.radiowaves.left.and.right")
                                    .font(.system(size: 10, weight: .medium))
                                Text("远程连接")
                                    .font(.system(size: 10.5, weight: .medium))
                            }
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 4)
                            .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                            .overlay(
                                Capsule().strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.55)
                            )
                        }
                        .menuStyle(.borderlessButton)
                        .fixedSize()
                        .help("配置或查看飞书 / Teams 远程接力")
                    }
                }
            }

            if let host = vm.snapshot?.host {
                let workspaces = vm.snapshot?.resolvedWorkspaces ?? []
                let wsCount = workspaces.count
                let hasWorkspaces = wsCount > 0
                let wsLabel: String = {
                    if isWorkspacePillDropTargeted {
                        return hasWorkspaces ? "松开添加" : "松开点亮"
                    }
                    if wsCount == 0 { return "添加工作区" }
                    if wsCount == 1 { return "工作区" }
                    return "工作区 · \(wsCount)"
                }()

                HStack(spacing: 6) {
                    ServiceStatusItem(
                        symbol: nil,
                        dotColor: host.online ? GlassPalette.onlineDot : GlassPalette.standbyDot,
                        label: host.online ? "Host 在线" : "Host 按需休眠"
                    )
                    .help(host.online ? "本地共享守护进程在线运行中" : "Host 当前按需休眠，有会话请求时毫秒级自动唤醒")

                    if host.isTeamsConnected {
                        ServiceStatusItem(
                            symbol: "iphone",
                            dotColor: GlassPalette.onlineDot,
                            label: host.teamsPillLabel,
                            action: { vm.showList(.teams) }
                        )
                        .help(host.teamsPillHelp)
                    }

                    let autoLearnOn = vm.snapshot?.autonomous_learning?.auto_learn_enabled ?? false
                    let autoLearnCount = vm.snapshot?.autonomous_learning?.auto_learn_enabled_count ?? 0
                    let autoLearnTotal = vm.snapshot?.autonomous_learning?.auto_learn_total_workspaces ?? wsCount
                    ServiceStatusItem(
                        symbol: autoLearnOn ? "bolt.circle.fill" : "bolt.circle",
                        dotColor: autoLearnOn ? GlassPalette.onlineDot : GlassPalette.standbyDot,
                        label: autoLearnOn ? "自动学习: 开" : "自动学习: 关",
                        symbolColor: autoLearnOn ? GlassPalette.onlineDot : nil,
                        symbolGlow: autoLearnOn,
                        showChevron: false,
                        action: {
                            if !vm.isBusyAction {
                                vm.toggleAllAtlasAutoLearn(enable: !autoLearnOn)
                            }
                        }
                    )
                    .help(
                        autoLearnOn
                            ? "已开启 \(autoLearnCount)/\(autoLearnTotal) 个工作区自动学习（会话补课 + 空闲周期表进化）· 点击一键关闭"
                            : "自动学习当前已关闭 · 点击一键对全部工作区开启"
                    )

                    ServiceStatusItem(
                        symbol: host.auto_dream ? "moon.fill" : "moon",
                        dotColor: nil,
                        label: "空闲整理",
                        symbolColor: host.auto_dream ? Color(red: 0.96, green: 0.72, blue: 0.16) : nil,
                        symbolGlow: host.auto_dream,
                        action: { vm.showList(.dream) }
                    )
                    .help(
                        host.auto_dream
                            ? "空闲自动整理已开启（🌙 点亮）· 点击查看详情、开关或立即整理"
                            : "空闲自动整理未开启 · 点击一键点亮开启或查看说明"
                    )

                    ServiceStatusItem(
                        symbol: isWorkspacePillDropTargeted
                            ? "folder.fill.badge.plus"
                            : (hasWorkspaces ? "folder.fill" : "folder.badge.plus"),
                        dotColor: nil,
                        label: wsLabel,
                        symbolColor: hasWorkspaces ? WorkspaceListView.litFolderColor : nil,
                        symbolGlow: hasWorkspaces,
                        isDropTargeted: isWorkspacePillDropTargeted,
                        showChevron: hasWorkspaces,
                        action: {
                            if hasWorkspaces {
                                vm.showList(.workspaces)
                            } else {
                                vm.pickAndAddWorkspaces()
                            }
                        }
                    )
                    .onDrop(of: [.fileURL], isTargeted: $isWorkspacePillDropTargeted) { providers in
                        vm.handleWorkspaceDrop(providers)
                    }
                    .help(
                        wsCount == 0
                            ? "直接拖入项目文件夹到此按钮一键点亮工作区，或点击选择目录"
                            : (wsCount == 1
                                ? "已点亮工作区 (\(workspaces[0].id)) · 点击查看详情或继续拖入文件夹添加更多工作区"
                                : "已点亮 \(wsCount) 个工作区 · 点击打开工作区列表，或直接拖入文件夹继续添加")
                    )

                    Spacer(minLength: 0)
                }
            }
        }
    }

    private func projectExperienceHubCard(_ snap: MenuBarSnapshot) -> some View {
        let auto = snap.autonomous_learning
        let today = snap.learning_today
        let pendGates = auto?.pending_candidates_total ?? 0
        let pendLearning = today?.pending ?? 0
        let dpoTotal = auto?.dpo_active_total ?? 0
        let recent24h = auto?.recent_pairs_24h ?? 0
        let watched = auto?.open_watched_prs_total ?? 0
        let retro7d = auto?.retrospected_prs_7d ?? 0
        let avgRework = auto?.avg_rework_per_pr_7d ?? 0.0
        let hasAttention = pendGates > 0 || pendLearning > 0

        let headline: String = {
            if pendGates > 0 {
                return "自主项目经验 · 待审门禁 \(pendGates) · 评审对照 \(dpoTotal)"
            }
            if recent24h > 0 {
                return "自主项目经验 · 评审对照 \(dpoTotal)（24h +\(recent24h)）"
            }
            if watched > 0 {
                return "自主项目经验 · 评审对照 \(dpoTotal) · 盯盘 PR \(watched)"
            }
            return "自主项目经验 · 评审对照 \(dpoTotal)"
        }()
        let subtitle: String = {
            if pendGates > 0 {
                return "发现 \(pendGates) 条零误报高频反模式，点击一键批准升格硬门禁"
            }
            if let pTotal = auto?.principles_total, pTotal > 0 {
                let cTotal = auto?.consolidated_fragments_total ?? 0
                let rtTotal = auto?.runtime_principles_total ?? 0
                return "抽象主法则 \(rtTotal)/\(pTotal) 已实证（归并 \(cTotal) 碎片）· 点击打开图谱或一键进化"
            }
            if retro7d > 0 {
                return "近 7 天复盘 \(retro7d) 个 PR · 均返工 \(String(format: "%.1f", avgRework)) 条/PR"
            }
            if watched > 0 {
                return "自动盯盘 \(watched) 个个人 PR · 点击查看新学对照、复盘或体检经验库"
            }
            return "已启用 \(auto?.enabled_collectors_count ?? 0) 仓自动采集 · 源码先验 + 运行实证 + PR 对照"
        }()

        return HStack(spacing: 8) {
            Button { vm.showList(.autonomous) } label: {
                HStack(spacing: 8) {
                    Image(systemName: pendGates > 0 ? "shield.lefthalf.filled.badge.checkmark" : "sparkles")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundColor(pendGates > 0 ? .orange : .accentColor)
                    VStack(alignment: .leading, spacing: 2.5) {
                        Text(headline)
                            .font(.system(size: 11.5, weight: .semibold))
                            .foregroundColor(pendGates > 0 ? .orange : GlassPalette.primaryLabel)
                            .lineLimit(1)
                        Text(subtitle)
                            .font(.system(size: 10.5))
                            .foregroundColor(GlassPalette.secondaryLabel)
                            .lineLimit(1)
                    }
                    Spacer(minLength: 0)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help(subtitle)

            Button { vm.openLearning(workspace: nil) } label: {
                HStack(spacing: 3.5) {
                    Image(systemName: "book.closed")
                        .font(.system(size: 9.5, weight: .medium))
                    Text(pendLearning > 0 ? "回顾 · 待审 \(pendLearning)" : "学习回顾")
                        .font(.system(size: 10, weight: .semibold))
                }
                .foregroundColor(pendLearning > 0 ? .orange : GlassPalette.primaryLabel)
                .padding(.horizontal, 8)
                .padding(.vertical, 5)
                .background(
                    Capsule().fill(
                        pendLearning > 0
                            ? Color.orange.opacity(colorScheme == .dark ? 0.20 : 0.13)
                            : GlassPalette.microCapsuleFill(colorScheme)
                    )
                )
            }
            .buttonStyle(.plain)
            .help(today?.headline ?? "查看近 7 天学习回顾与待复核候选经验")
        }
        .padding(.horizontal, 11)
        .padding(.vertical, 8.5)
        .liquidDroplet(cornerRadius: 14, emphasized: hasAttention)
    }

    private func quickKnowledgeBar(_ snap: MenuBarSnapshot) -> some View {
        HStack {
            Button { vm.showList(.catalog(.memo)) } label: {
                Label("全部知识 (\(snap.totals.memos + snap.totals.claims + snap.totals.solutions))", systemImage: "books.vertical")
            }
            .help("浏览全部本地经验、实证与自动化契约")
            Spacer()
            Button("24h 命中 \(snap.totals.today_hits) · 累计 \(snap.totals.total_hits) 次") { vm.openHitsBreakdown() }
        }
        .buttonStyle(.link)
        .font(.caption)
    }

    private func emptyState(icon: String, title: String, subtitle: String) -> some View {
        VStack(spacing: 8) {
            Image(systemName: icon)
                .font(.system(size: 24, weight: .light))
                .foregroundColor(GlassPalette.tertiaryLabel)
            Text(title)
                .font(.system(size: 12, weight: .medium))
                .foregroundColor(GlassPalette.primaryLabel)
            Text(subtitle)
                .font(.system(size: 11))
                .foregroundColor(GlassPalette.secondaryLabel)
                .multilineTextAlignment(.center)
                .padding(.horizontal, 24)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 48)
    }

    private var footerSection: some View {
        VStack(spacing: 7) {
            if !vm.toastMessage.isEmpty {
                Text(vm.toastMessage)
                    .font(.system(size: 10.5, weight: .medium))
                    .foregroundColor(GlassPalette.secondaryLabel)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            Rectangle()
                .fill(Color.white.opacity(colorScheme == .dark ? 0.12 : 0.45))
                .frame(height: 0.6)
            HStack(spacing: 6) {
                Menu {
                    Button("打开本地门户（HTML）") { vm.openPortal() }
                    Button("隔空投送 .noomesh 经验包") { vm.shareBundleViaAirDrop() }
                    Button("导入 .noomesh 经验包…") { vm.pickAndImportBundle() }
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: "ellipsis.circle")
                            .font(.system(size: 10.5, weight: .medium))
                        Text("更多")
                            .font(.system(size: 11, weight: .medium))
                    }
                    .foregroundColor(GlassPalette.primaryLabel)
                    .padding(.horizontal, 9.5)
                    .padding(.vertical, 5)
                    .background(Capsule().fill(GlassPalette.microCapsuleFill(colorScheme)))
                    .overlay(
                        Capsule().strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.55)
                    )
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                .disabled(vm.isBusyAction)
                .help("导出本地门户、隔空投送或导入 .noomesh 经验包")

                LiquidCapsuleButton(
                    title: "整理",
                    systemImage: "arrow.triangle.2.circlepath",
                    disabled: vm.isBusyAction,
                    action: { vm.runDreamPass() }
                )

                Spacer(minLength: 2)

                Button(action: { vm.refreshDashboardAndList() }) {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundColor(GlassPalette.secondaryLabel)
                        .frame(width: 26, height: 26)
                        .background(
                            Circle()
                                .fill(GlassPalette.microCapsuleFill(colorScheme))
                        )
                        .overlay(
                            Circle()
                                .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.55)
                        )
                }
                .buttonStyle(.plain)
                .help("刷新状态")

                Button(action: { vm.updateToLatest() }) {
                    HStack(spacing: 4) {
                        if vm.isUpdating {
                            ProgressView()
                                .controlSize(.mini)
                                .scaleEffect(0.72)
                        } else {
                            Image(systemName: "arrow.down.circle")
                                .font(.system(size: 10.5, weight: .medium))
                        }
                        Text(vm.isUpdating ? "更新中" : "更新")
                            .font(.system(size: 11, weight: .medium))
                    }
                    .foregroundColor(GlassPalette.primaryLabel)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 5)
                    .background(
                        Capsule()
                            .fill(GlassPalette.microCapsuleFill(colorScheme))
                    )
                    .overlay(
                        Capsule()
                            .strokeBorder(GlassPalette.specularRimGradient(colorScheme), lineWidth: 0.55)
                    )
                }
                .buttonStyle(.plain)
                .disabled(vm.isBusyAction)
                .opacity(vm.isBusyAction && !vm.isUpdating ? 0.55 : 1.0)
                .help("一键更新到最新版本")
            }
        }
    }
}

// MARK: - Floating Liquid Glass Panel & AppKit Status Bar Controller

enum DashboardPanelMetrics {
    static let width: CGFloat = 476
    static let preferredHeight: CGFloat = 880
    static let minHeight: CGFloat = 480
    static let topGap: CGFloat = 6
    static let screenMargin: CGFloat = 8

    static func resolvedHeight(anchorMinY: CGFloat, visibleFrame: NSRect) -> CGFloat {
        let maxAvailable = floor(anchorMinY - visibleFrame.minY - topGap - screenMargin)
        guard maxAvailable >= minHeight else {
            return max(minHeight, min(preferredHeight, floor(visibleFrame.height - screenMargin * 2)))
        }
        return min(preferredHeight, maxAvailable)
    }
}

final class FloatingGlassPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private var statusItem: NSStatusItem!
    private var panel: FloatingGlassPanel!
    private var viewModel: DashboardViewModel!
    private var globalClickMonitor: Any?
    private var localKeyMonitor: Any?
    private var suspendAutoDismiss: Bool = false

    func applicationWillTerminate(_ notification: Notification) {
        viewModel?.cancelFeishuScan()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let cli = RuntimeCLI.parseFromCommandLine()
        viewModel = DashboardViewModel(cli: cli)
        viewModel.onSuspendAutoDismiss = { [weak self] suspended in
            self?.suspendAutoDismiss = suspended
        }

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            button.image = makeNooMeshStatusBarImage(pointSize: 18.5)
            button.imagePosition = .imageLeading
            button.font = NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .medium)
            button.target = self
            button.action = #selector(togglePanel(_:))
            button.toolTip = "NooMesh · 本地知识实时状态"
        }

        buildFloatingGlassPanel()

        viewModel.onStatusBarChange = { [weak self] snap in
            self?.updateStatusButton(snap)
        }
        viewModel.startPolling()
    }

    private func buildFloatingGlassPanel() {
        let initialSize = NSSize(width: DashboardPanelMetrics.width, height: viewModel.panelHeight)
        let rect = NSRect(origin: .zero, size: initialSize)
        panel = FloatingGlassPanel(
            contentRect: rect,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.level = .popUpMenu
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]
        panel.isMovableByWindowBackground = false
        panel.delegate = self

        let hostingView = NSHostingView(rootView: DashboardPopoverView(vm: viewModel))
        if #available(macOS 13.0, *) {
            hostingView.sizingOptions = []
        }
        hostingView.frame = rect
        hostingView.autoresizingMask = [.width, .height]

        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            let glassRoot = NSGlassEffectView(frame: rect)
            glassRoot.cornerRadius = 26
            glassRoot.style = .regular
            glassRoot.autoresizingMask = [.width, .height]
            glassRoot.contentView = hostingView
            panel.contentView = glassRoot
            return
        }
        #endif

        let fallbackBlur = NSVisualEffectView(frame: rect)
        fallbackBlur.material = .hudWindow
        fallbackBlur.blendingMode = .behindWindow
        fallbackBlur.state = .active
        fallbackBlur.wantsLayer = true
        fallbackBlur.layer?.cornerRadius = 26
        fallbackBlur.layer?.cornerCurve = .continuous
        fallbackBlur.layer?.masksToBounds = true
        fallbackBlur.autoresizingMask = [.width, .height]
        fallbackBlur.addSubview(hostingView)
        panel.contentView = fallbackBlur
    }

    private func updateStatusButton(_ snap: MenuBarSnapshot?) {
        guard let button = statusItem.button, let snap = snap else { return }
        let hits = snap.totals.today_hits
        let active = snap.totals.active_sessions
        if active > 0 {
            button.title = hits > 0 ? " \(hits)·" : " ·"
        } else if hits > 0 {
            button.title = " \(hits)"
        } else {
            button.title = ""
        }
        let timeTip = snap.time_gauge.map { " · 排查累计净省 ~\($0.total_net_formatted)" } ?? ""
        button.toolTip = "NooMesh · 累计净省 ~\(snap.gas_gauge.total_saved_formatted) Tokens (24h +\(snap.gas_gauge.today_saved_formatted))\(timeTip) · 24h 命中 \(hits) 次 · \(active) 个会话执行中"
    }

    @objc private func togglePanel(_ sender: AnyObject?) {
        if panel.isVisible {
            closePanel()
        } else {
            showPanel()
        }
    }

    private func showPanel() {
        guard let button = statusItem.button, let btnWindow = button.window else { return }
        let btnRectInWindow = button.convert(button.bounds, to: nil)
        let btnScreenRect = btnWindow.convertToScreen(btnRectInWindow)
        let screenFrame = (btnWindow.screen ?? NSScreen.main)?.visibleFrame
            ?? NSRect(x: 0, y: 0, width: 1440, height: 900)

        let panelHeight = DashboardPanelMetrics.resolvedHeight(
            anchorMinY: btnScreenRect.minY,
            visibleFrame: screenFrame
        )
        if viewModel.panelHeight != panelHeight {
            viewModel.panelHeight = panelHeight
        }
        var originX = round(btnScreenRect.midX - DashboardPanelMetrics.width / 2.0)
        originX = max(
            screenFrame.minX + DashboardPanelMetrics.screenMargin,
            min(originX, screenFrame.maxX - DashboardPanelMetrics.width - DashboardPanelMetrics.screenMargin)
        )
        let originY = max(
            screenFrame.minY + DashboardPanelMetrics.screenMargin,
            btnScreenRect.minY - panelHeight - DashboardPanelMetrics.topGap
        )

        panel.setFrame(
            NSRect(x: originX, y: originY, width: DashboardPanelMetrics.width, height: panelHeight),
            display: true
        )
        panel.alphaValue = 0.0
        button.highlight(true)
        panel.makeKeyAndOrderFront(nil)
        viewModel.setPopoverVisible(true)
        installDismissMonitors()

        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.16
            ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
            panel.animator().alphaValue = 1.0
        }
    }

    private func closePanel() {
        guard panel.isVisible else { return }
        removeDismissMonitors()
        statusItem.button?.highlight(false)
        viewModel.setPopoverVisible(false)
        viewModel.resetDetailWithoutAnimation()
        panel.orderOut(nil)
    }

    private func installDismissMonitors() {
        removeDismissMonitors()
        globalClickMonitor = NSEvent.addGlobalMonitorForEvents(
            matching: [.leftMouseDown, .leftMouseUp, .rightMouseDown, .otherMouseDown]
        ) { [weak self] event in
            let eventType = event.type
            Task { @MainActor [weak self] in
                guard let self = self, self.panel.isVisible, !self.suspendAutoDismiss else { return }
                let mouseLoc = NSEvent.mouseLocation
                if let btnFrame = self.statusItem.button?.window?.frame, btnFrame.contains(mouseLoc) {
                    return
                }
                if self.panel.frame.contains(mouseLoc) {
                    return
                }
                if eventType == .leftMouseDown {
                    // Defer closing on outside leftMouseDown so the user can grab a folder in Finder
                    // and drag-drop it directly onto the open NooMesh panel without the panel vanishing.
                    let baselineDragCount = NSPasteboard(name: .drag).changeCount
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.45) { [weak self] in
                        guard let self = self, self.panel.isVisible, !self.suspendAutoDismiss else { return }
                        if (NSEvent.pressedMouseButtons & 1) != 0,
                           NSPasteboard(name: .drag).changeCount == baselineDragCount,
                           !self.panel.frame.contains(NSEvent.mouseLocation) {
                            self.closePanel()
                        }
                    }
                    return
                }
                self.closePanel()
            }
        }
        localKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            if event.keyCode == 53 { // Escape
                Task { @MainActor [weak self] in
                    guard let self = self else { return }
                    if self.viewModel.inspectedKindInfo != nil {
                        self.viewModel.dismissKindDefinition()
                    } else if self.viewModel.isShowingDetail {
                        self.viewModel.closeKnowledgeDetail()
                    } else if self.viewModel.listScreen != .overview {
                        self.viewModel.showList(.overview)
                    } else {
                        self.closePanel()
                    }
                }
                return nil
            }
            return event
        }
    }

    private func removeDismissMonitors() {
        if let monitor = globalClickMonitor {
            NSEvent.removeMonitor(monitor)
            globalClickMonitor = nil
        }
        if let monitor = localKeyMonitor {
            NSEvent.removeMonitor(monitor)
            localKeyMonitor = nil
        }
    }

    func windowDidResignKey(_ notification: Notification) {
        guard !suspendAutoDismiss else { return }
        if (NSEvent.pressedMouseButtons & 1) != 0 {
            return
        }
        closePanel()
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard let firstBundle = urls.first(where: { $0.pathExtension.lowercased() == "noomesh" }) else {
            return
        }
        if !panel.isVisible {
            showPanel()
        }
        viewModel.importBundleFile(at: firstBundle)
    }
}

// MARK: - Single-Instance Lock & Entrypoint

private var globalLockFD: Int32 = -1

private func acquireSingleInstanceLock(homePath: String) -> Bool {
    let fm = FileManager.default
    try? fm.createDirectory(atPath: homePath, withIntermediateDirectories: true)
    let lockPath = (homePath as NSString).appendingPathComponent("menubar.lock")
    let fd = open(lockPath, O_CREAT | O_RDWR | O_CLOEXEC, S_IRUSR | S_IWUSR)
    guard fd >= 0 else { return false }
    if flock(fd, LOCK_EX | LOCK_NB) != 0 {
        close(fd)
        return false
    }
    globalLockFD = fd
    let pidPath = (homePath as NSString).appendingPathComponent("menubar.pid")
    let pidText = "\(getpid())\n"
    try? pidText.write(toFile: pidPath, atomically: true, encoding: .utf8)
    return true
}

private func releaseSingleInstanceLock() {
    if globalLockFD >= 0 {
        flock(globalLockFD, LOCK_UN)
        close(globalLockFD)
        globalLockFD = -1
    }
}

private func relaunchMenuBarProcess(argv: [String]) {
    guard !argv.isEmpty else { return }
    let oldPID = getpid()
    releaseSingleInstanceLock()
    let helper = Process()
    helper.executableURL = URL(fileURLWithPath: "/bin/sh")
    helper.arguments = [
        "-c",
        "pid=\"$1\"; shift; i=0; while kill -0 \"$pid\" 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done; exec \"$@\"",
        "--",
        "\(oldPID)",
    ] + argv
    helper.standardInput = FileHandle.nullDevice
    helper.standardOutput = FileHandle.nullDevice
    helper.standardError = FileHandle.nullDevice
    try? helper.run()
    NSApplication.shared.terminate(nil)
}

@main
struct NooMeshMenuBarMain {
    static func main() {
        let cli = RuntimeCLI.parseFromCommandLine()
        guard acquireSingleInstanceLock(homePath: cli.homePath) else {
            // Another instance already owns the menu bar icon; exit quietly.
            exit(0)
        }
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let delegate = AppDelegate()
        app.delegate = delegate
        app.run()
    }
}
