import { createPoller } from '@fusion/web-sdk';
import {
    DataTable,
    EmptyState,
    ErrorState,
    FormField,
    SelectInput,
    SkeletonLines,
    SubmitButton,
    TextInput,
    useAutoRetry,
} from '@fusion/web-ui';
import { useEffect, useRef, useState } from 'react';
import { rpc } from '../../api';
import { PageHeader } from '../../components/PageHeader';
import { Tabs } from '../../components/ui/Tabs';
import { Textarea } from '../../components/ui/Textarea';
import { useT } from '../../i18n';
import { sdk } from '../../sdk';

// Team console: swarm agents / plaza chat rooms / orchestration — team.* RPC.
// Plaza messages poll every 5s.
interface SwarmAgent {
    name?: string;
    agent_id?: string;
    graph_id?: string;
    role?: string;
    status?: string;
}

interface PlazaMessage {
    role?: string;
    sender?: string;
    content?: string;
    created_at?: string;
}

interface OrchestrateResult {
    results?: unknown;
    errors?: unknown;
    summary?: string;
    total_duration?: number;
}

const TABS = ['swarm', 'plaza', 'orchestrate', 'lead'] as const;

const PATTERNS = ['sequential', 'debate', 'consensus', 'relay'];

export function TeamPage() {
    const t = useT();
    const [tab, setTab] = useState<string>('swarm');

    return (
        <div>
            {/* i18n: user-facing */}
            <PageHeader title={t('团队', 'Team')} />
            <Tabs
                tabs={TABS.map((k) => ({
                    key: k,
                    label:
                        k === 'swarm'
                            ? // i18n: user-facing
                              t('蜂群', 'Swarm')
                            : k === 'plaza'
                              ? // i18n: user-facing
                                t('广场', 'Plaza')
                              : k === 'lead'
                                ? // i18n: user-facing
                                  t('Lead 调度', 'Lead')
                                : // i18n: user-facing
                                  t('编排', 'Orchestrate'),
                }))}
                active={tab}
                onChange={setTab}
            />
            <div className="pt-3">
                {tab === 'swarm' ? <SwarmSection /> : null}
                {tab === 'plaza' ? <PlazaSection /> : null}
                {tab === 'orchestrate' ? <OrchestrateSection /> : null}
                {tab === 'lead' ? <LeadSection /> : null}
            </div>
        </div>
    );
}

function SwarmSection() {
    const t = useT();
    const { data, error, loading, attempt, manualRetry } = useAutoRetry(
        () => rpc<{ agents: SwarmAgent[] }>('team.swarm_agents', {}),
        []
    );

    const rows = data?.agents ?? [];

    return (
        <div className="px-4">
            {loading && attempt === 0 && rows.length === 0 ? (
                <SkeletonLines rows={3} />
            ) : error ? (
                <ErrorState
                    message={(error as Error).message}
                    // i18n: user-facing
                    retryLabel={t('重试', 'Retry')}
                    onRetry={manualRetry}
                    retrying={attempt}
                />
            ) : rows.length === 0 ? (
                <EmptyState
                    // i18n: user-facing
                    title={t('暂无蜂群 Agent', 'no swarm agents')}
                    description={t(
                        // i18n: user-facing
                        '创建带 team 角色的 agent 后展示',
                        'create agents with team roles'
                    )}
                />
            ) : (
                <DataTable<SwarmAgent>
                    rows={rows}
                    rowKey={(a) => a.agent_id || a.name || ''}
                    pageSize={15}
                    columns={[
                        {
                            key: 'name',
                            // i18n: user-facing
                            header: t('名称', 'Name'),
                            render: (a) => a.name || a.agent_id || '-',
                        },
                        { key: 'agent_id', header: 'Agent ID', render: (a) => a.agent_id ?? '-' },
                        {
                            key: 'graph_id',
                            // i18n: user-facing
                            header: t('图', 'Graph'),
                            render: (a) => (
                                <span className="font-mono text-xs">{a.graph_id ?? '-'}</span>
                            ),
                        },
                        // i18n: user-facing
                        { key: 'role', header: t('角色', 'Role'), render: (a) => a.role ?? '-' },
                        {
                            key: 'status',
                            // i18n: user-facing
                            header: t('状态', 'Status'),
                            render: (a) => a.status ?? '-',
                        },
                    ]}
                />
            )}
        </div>
    );
}

function PlazaSection() {
    const t = useT();
    const [channels, setChannels] = useState<string[]>([]);
    const [activeChannel, setActiveChannel] = useState<string | null>(null);
    const [messages, setMessages] = useState<PlazaMessage[]>([]);
    const [draft, setDraft] = useState('');
    const [error, setError] = useState('');
    const [loaded, setLoaded] = useState(false);
    const channelRef = useRef<string | null>(null);
    channelRef.current = activeChannel;

    const refresh = async () => {
        const channel = channelRef.current;
        if (!channel) return;
        try {
            const res = await rpc<{ messages: PlazaMessage[] }>('team.plaza_messages', { channel });
            setMessages(res.messages ?? []);
            setError('');
        } catch (e) {
            setError((e as Error).message);
        }
    };

    useEffect(() => {
        let cancelled = false;
        (async () => {
            try {
                const res = await rpc<{ channels: string[] }>('team.plaza_channels', {});
                if (cancelled) return;
                const list = res.channels ?? [];
                setChannels(list);
                if (list.length > 0) setActiveChannel(list[0]);
                setLoaded(true);
            } catch (e) {
                if (!cancelled) setError((e as Error).message);
            }
        })();
        return () => {
            cancelled = true;
        };
    }, []);

    // biome-ignore lint/correctness/useExhaustiveDependencies: intentional: refetch on channel switch
    useEffect(() => {
        if (activeChannel) refresh();
    }, [activeChannel]);

    // biome-ignore lint/correctness/useExhaustiveDependencies: intentional: refetch on channel switch
    useEffect(() => {
        const poller = createPoller({ intervalMs: 5000, onTick: refresh });
        poller.start(true);
        return () => poller.stop();
    }, []);

    const send = async () => {
        if (!activeChannel || !draft.trim()) return;
        try {
            await rpc('team.plaza_break_in', { channel: activeChannel, content: draft.trim() });
            setDraft('');
            refresh();
        } catch (e) {
            sdk.toast.show({ level: 'error', message: (e as Error).message });
        }
    };

    return (
        <div className="flex flex-col gap-3 px-4">
            {error ? (
                // i18n: user-facing
                <ErrorState message={error} retryLabel={t('重试', 'Retry')} onRetry={refresh} />
            ) : !loaded ? (
                <SkeletonLines rows={3} />
            ) : channels.length === 0 ? (
                // i18n: user-facing
                <EmptyState title={t('暂无频道', 'no channels')} />
            ) : (
                <>
                    <div className="flex flex-wrap gap-2">
                        {channels.map((ch) => (
                            <button
                                key={ch}
                                type="button"
                                onClick={() => setActiveChannel(ch)}
                                className={`rounded-md border px-3 py-1.5 text-sm ${
                                    activeChannel === ch
                                        ? 'border-brand text-brand'
                                        : 'border-border text-text-secondary'
                                }`}
                            >
                                {ch}
                            </button>
                        ))}
                    </div>
                    <div className="flex max-h-96 flex-col gap-2 overflow-y-auto rounded-card border border-border bg-bg-elevated p-4">
                        {messages.length === 0 ? (
                            <span className="text-sm text-text-secondary">
                                {/* i18n: user-facing */}
                                {t('暂无消息', 'no messages')}
                            </span>
                        ) : (
                            messages.map((m, i) => (
                                <div key={i} className="text-sm">
                                    <span className="font-medium">{m.sender || m.role || '-'}</span>
                                    <span className="text-text-secondary">: </span>
                                    <span>{m.content ?? ''}</span>
                                </div>
                            ))
                        )}
                    </div>
                    <div className="flex gap-2">
                        <TextInput
                            value={draft}
                            onChange={setDraft}
                            // i18n: user-facing
                            placeholder={t('输入消息…', 'type a message…')}
                        />
                        <SubmitButton
                            // i18n: user-facing
                            label={t('发送', 'Send')}
                            onAction={send}
                            disabled={!activeChannel || !draft.trim()}
                        />
                    </div>
                </>
            )}
        </div>
    );
}

function OrchestrateSection() {
    const t = useT();
    const [objective, setObjective] = useState('');
    const [pattern, setPattern] = useState('sequential');
    const [maxRounds, setMaxRounds] = useState('3');
    const [result, setResult] = useState<OrchestrateResult | null>(null);
    const [busy, setBusy] = useState(false);

    const run = async () => {
        if (!objective.trim()) return;
        setBusy(true);
        setResult(null);
        try {
            const res = await rpc<OrchestrateResult>('team.orchestrate', {
                input: objective.trim(),
                pattern,
                max_rounds: Number(maxRounds) || 3,
            });
            setResult(res);
        } catch (e) {
            sdk.toast.show({ level: 'error', message: (e as Error).message });
        } finally {
            setBusy(false);
        }
    };

    const patternOptions = PATTERNS.map((p) => ({ value: p, label: p }));

    return (
        <div className="flex flex-col gap-3 px-4">
            {/* i18n: user-facing */}
            <FormField label={t('目标', 'Objective')} required>
                <Textarea value={objective} onChange={setObjective} rows={4} />
            </FormField>
            {/* i18n: user-facing */}
            <FormField label={t('模式', 'Pattern')}>
                <SelectInput value={pattern} onChange={setPattern} options={patternOptions} />
            </FormField>
            {/* i18n: user-facing */}
            <FormField label={t('最大轮数', 'Max rounds')}>
                <TextInput value={maxRounds} onChange={setMaxRounds} type="number" />
            </FormField>
            <div>
                <SubmitButton
                    // i18n: user-facing
                    label={t('编排', 'Orchestrate')}
                    onAction={run}
                    disabled={busy || !objective.trim()}
                />
            </div>
            {result ? (
                <div className="rounded-card border border-border bg-bg-elevated p-4 text-sm">
                    <div className="flex items-center gap-2">
                        {/* i18n: user-facing */}
                        <span className="text-text-secondary">{t('耗时', 'Duration')}:</span>
                        <span className="font-medium">
                            {result.total_duration != null ? `${result.total_duration}s` : '-'}
                        </span>
                    </div>
                    {result.summary ? (
                        <div className="mt-2 whitespace-pre-wrap">{result.summary}</div>
                    ) : null}
                    {result.results ? (
                        <pre className="mt-2 overflow-x-auto font-mono text-xs text-text-secondary">
                            {JSON.stringify(result.results, null, 2)}
                        </pre>
                    ) : null}
                    {result.errors && (result.errors as unknown[]).length > 0 ? (
                        <pre className="mt-2 overflow-x-auto font-mono text-xs text-error">
                            {JSON.stringify(result.errors, null, 2)}
                        </pre>
                    ) : null}
                </div>
            ) : null}
        </div>
    );
}

// P2-8 web surface: lead run monitor. Polls teams.lead_status for a team and
// renders the run counters plus the verdict-log tail — parallel_batch
// entries (dependency-aware parallel dispatch) get a highlighted badge with
// the batch size; dispatch_failed/parallel requeue entries surface inline.
interface VerdictLogRow {
    kind?: string;
    round?: number;
    payload?: Record<string, unknown>;
}

interface LeadStatus {
    status?: string;
    running?: boolean;
    lead_id?: string;
    round?: number;
    n_stalls?: number;
    replan_count?: number;
    last_verdict?: Record<string, unknown>;
    verdict_log?: VerdictLogRow[];
    tasks?: Record<string, { status?: string; assignee?: string }>;
}

const VERDICT_KIND_LABELS: Record<string, { zh: string; en: string }> = {
    parallel_batch: { zh: '并行批次', en: 'parallel batch' },
    dispatch_failed: { zh: '派发失败', en: 'dispatch failed' },
    dispatch_deferred: { zh: '前置条件延迟', en: 'deferred' },
    replan: { zh: '重规划', en: 'replan' },
    stall: { zh: '停滞', en: 'stall' },
    completion: { zh: '完成', en: 'completion' },
    budget_stop: { zh: '预算停止', en: 'budget stop' },
    stopped: { zh: '已停止', en: 'stopped' },
};

export function LeadSection() {
    const t = useT();
    const [teams, setTeams] = useState<string[]>([]);
    const [team, setTeam] = useState('');
    const [status, setStatus] = useState<LeadStatus | null>(null);
    const [error, setError] = useState('');
    const teamRef = useRef('');
    teamRef.current = team;

    useEffect(() => {
        let cancelled = false;
        (async () => {
            try {
                const res = await rpc<{ teams?: Array<{ name?: string }> }>('teams.list', {});
                if (cancelled) return;
                const names = (res.teams ?? []).map((x) => String(x.name ?? '')).filter(Boolean);
                setTeams(names);
                setTeam((prev) => prev || names[0] || '');
            } catch (e) {
                if (!cancelled) setError((e as Error).message);
            }
        })();
        return () => {
            cancelled = true;
        };
    }, []);

    useEffect(() => {
        if (!team) return;
        let cancelled = false;
        const poll = async () => {
            try {
                const res = await rpc<LeadStatus>('teams.lead_status', { team: teamRef.current });
                if (!cancelled) {
                    setStatus(res);
                    setError('');
                }
            } catch (e) {
                if (!cancelled) setError((e as Error).message);
            }
        };
        void poll();
        const poller = createPoller({
            intervalMs: 5000,
            onTick: async () => {
                await poll();
            },
        });
        poller.start(false);
        return () => {
            cancelled = true;
            poller.stop();
        };
    }, [team]);

    const rows = status?.verdict_log ?? [];

    return (
        <div className="px-4">
            <FormField label={t('团队', 'Team')}>
                <SelectInput
                    value={team}
                    onChange={setTeam}
                    options={teams.map((n) => ({ value: n, label: n }))}
                />
            </FormField>
            {error ? <ErrorState message={error} /> : null}
            {status && (status.lead_id || status.running) ? (
                <div className="mb-3 flex flex-wrap items-center gap-3 text-xs text-text-secondary">
                    <span className={status.running ? 'text-success' : ''}>
                        {status.running ? t('运行中', 'running') : t('未运行', 'idle')}
                    </span>
                    <span>{status.lead_id ?? '-'}</span>
                    <span>
                        {t('轮次', 'round')}: {status.round ?? 0}
                    </span>
                    <span>
                        {t('停滞', 'stalls')}: {status.n_stalls ?? 0}
                    </span>
                    <span>
                        {t('重规划', 'replans')}: {status.replan_count ?? 0}
                    </span>
                </div>
            ) : null}
            {rows.length === 0 ? (
                <EmptyState
                    // i18n: user-facing
                    title={t('暂无 Lead 运行', 'no lead run')}
                    description={t(
                        // i18n: user-facing
                        '通过 teams.lead_start 启动后显示调度日志',
                        'start a lead with teams.lead_start to see the schedule log'
                    )}
                />
            ) : (
                <div className="space-y-1 font-mono text-xs">
                    {rows.map((row, i) => {
                        const kind = String(row.kind ?? '');
                        const meta = VERDICT_KIND_LABELS[kind];
                        const isParallel = kind === 'parallel_batch';
                        return (
                            <div
                                key={i}
                                className={
                                    isParallel
                                        ? 'rounded border border-brand/40 bg-brand/5 px-2 py-1'
                                        : 'rounded bg-bg-elevated px-2 py-1'
                                }
                            >
                                <span className="text-brand">
                                    {meta ? t(meta.zh, meta.en) : kind || 'event'}
                                </span>
                                <span className="text-text-secondary"> · r{row.round ?? '-'}</span>
                                {isParallel && row.payload?.size != null ? (
                                    <span className="ml-1 text-brand">
                                        ×{String(row.payload.size)}
                                    </span>
                                ) : null}
                                {row.payload && Object.keys(row.payload).length > 0 ? (
                                    <div className="mt-0.5 whitespace-pre-wrap break-all text-text-secondary">
                                        {JSON.stringify(row.payload).slice(0, 200)}
                                    </div>
                                ) : null}
                            </div>
                        );
                    })}
                </div>
            )}
        </div>
    );
}
