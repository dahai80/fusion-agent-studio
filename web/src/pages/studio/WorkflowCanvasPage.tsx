// N13 (#352): graphical workflow canvas — React Flow over the single server
// graph JSON schema. Typed ports with connect-rejection, node inspector,
// and canvas-as-governance-panel (run SSE events stream onto the canvas).
// Langflow-parity batch (#393-#398, audit-1020): schema-driven config forms,
// sidebar drag-onto-canvas, pre-save validation, import/export + templates,
// edge labels, single-node test run, visual grouping.
import {
    Background,
    BackgroundVariant,
    type Connection,
    Controls,
    type Edge,
    Handle,
    MarkerType,
    MiniMap,
    type Node,
    type NodeChange,
    type NodeTypes,
    Position,
    ReactFlow,
    ReactFlowProvider,
    addEdge,
    useEdgesState,
    useNodesState,
    useReactFlow,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { ConfirmDialog } from '@fusion/web-ui';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, apiBase, rpc } from '../../api';
import { useT } from '../../i18n';
import {
    type FieldSpec,
    type GraphIssue,
    type GraphJson,
    NODE_TYPES,
    type RfEdge,
    type RfNode,
    type ServerNode,
    canConnect,
    fieldsForNode,
    fromRf,
    inPortType,
    maxOutEdges,
    nodeCardSummary,
    outPortType,
    stripSessionSecrets,
    toRfEdges,
    toRfNodes,
    validateGraphClient,
} from '../../lib/graphSchema';
import { paletteGroups } from '../../lib/nodeRegistry';
import { getSecret, hasSecret, isSecretField, setSecret } from '../../lib/secretStore';
import { standaloneApiKey } from '../../sdk';

const PORT_COLOR: Record<string, string> = {
    flow: '#6b7280',
    branch: '#d97706',
    fan: '#0ea5e9',
};

const CANVAS_GRAPH_KEY = 'fusion.canvas.graphId';
const PIN_KEY_PREFIX = 'fusion.canvas.pins.';

// #394: sidebar palette split — execution flow vs intelligence nodes.
// #552: groups derived from the #551 node registry (17-type unified taxonomy
// grouped by category); server-compatible types are draggable, the rest show
// as planned (disabled) so the palette mirrors the registry without letting
// a non-executable node type into the server graph.
const NODE_GROUPS = paletteGroups();

// #568: registry-grounded catalog for graph.nl_plan — executable types only,
// deduped; the model can never emit a type outside this list (server re-checks).
const NL_CATALOG = Array.from(
    new Map(
        NODE_GROUPS.flatMap((g) => g.entries)
            .filter((e) => !e.planned)
            .map((e) => [e.serverType, { type: e.serverType, label: e.displayName }])
    ).values()
);

// #396: examples/*.json templates bundled at build time (no runtime disk read).
const TEMPLATES: Array<{ name: string; graph: GraphJson }> = (() => {
    const modules = import.meta.glob('../../../../examples/*.json', {
        eager: true,
        query: '?raw',
        import: 'default',
    });
    const out: Array<{ name: string; graph: GraphJson }> = [];
    for (const [path, raw] of Object.entries(modules)) {
        try {
            out.push({
                name: path.split('/').pop() || path,
                graph: JSON.parse(raw as string) as GraphJson,
            });
        } catch {
            // skip malformed template
        }
    }
    return out.sort((a, b) => a.name.localeCompare(b.name));
})();

type FusionNodeData = {
    label: string;
    nodeType: string;
    config: ServerNode;
    pinned?: boolean;
    breakpoint?: boolean;
    // #406: live per-node badges from the run SSE stream.
    tokens?: number;
    toolCalls?: number;
    runStatus?: string;
};

function FusionNode(props: { data: FusionNodeData; selected?: boolean }) {
    const { data, selected } = props;
    const inP = inPortType(data.nodeType);
    const outP = outPortType(data.nodeType);
    const cap = maxOutEdges(data.nodeType);
    return (
        <div
            className={`rounded-lg border px-3 py-2 min-w-[140px] bg-bg-elevated text-xs shadow-sm ${
                selected ? 'border-brand' : 'border-border'
            }`}
        >
            {inP !== null && (
                <Handle
                    type="target"
                    position={Position.Left}
                    data-port-type={inP}
                    style={{ backgroundColor: PORT_COLOR[inP], width: 12, height: 12 }}
                />
            )}
            <div className="font-medium text-text-primary flex items-center gap-1">
                {data.label}
                {data.pinned ? <span title="data pinned">📌</span> : null}
                {data.breakpoint ? <span title="breakpoint">⏸</span> : null}
            </div>
            <div className="text-[10px] text-text-secondary mt-0.5 flex items-center gap-1">
                <span className="rounded bg-brand/10 text-brand px-1">{data.nodeType}</span>
                {nodeCardSummary(data.config) ? (
                    <span className="truncate max-w-[160px]" title={nodeCardSummary(data.config)}>
                        · {nodeCardSummary(data.config)}
                    </span>
                ) : null}
            </div>
            {data.tokens || data.toolCalls || data.runStatus ? (
                <div className="mt-1 flex items-center gap-1 text-[9px]">
                    {data.tokens ? (
                        <span className="rounded bg-brand/10 px-1 tabular-nums text-brand">
                            {data.tokens} tok
                        </span>
                    ) : null}
                    {data.toolCalls ? (
                        <span className="rounded bg-bg-muted px-1 tabular-nums text-text-secondary">
                            {data.toolCalls} calls
                        </span>
                    ) : null}
                    {data.runStatus === 'error' || data.runStatus === 'failed' ? (
                        <span className="rounded bg-error/15 px-1 text-error">failed</span>
                    ) : data.runStatus === 'done' || data.runStatus === 'result' ? (
                        <span className="rounded bg-success/15 px-1 text-success">ok</span>
                    ) : null}
                </div>
            ) : null}
            {outP !== null && (
                <div className="text-[9px] text-text-secondary mt-1">
                    {cap === Number.POSITIVE_INFINITY
                        ? 'multi-out'
                        : cap === 1
                          ? 'single-out'
                          : 'no-out'}
                </div>
            )}
            {outP !== null && (
                <Handle
                    type="source"
                    position={Position.Right}
                    data-port-type={outP}
                    style={{ backgroundColor: PORT_COLOR[outP], width: 12, height: 12 }}
                />
            )}
        </div>
    );
}

// #398-6c: visual group container — dashed box, no ports, not a runtime node.
function FusionGroup(props: { data: FusionNodeData; selected?: boolean }) {
    const { data, selected } = props;
    return (
        <div
            className={`h-full w-full rounded-xl border-2 border-dashed px-3 py-2 ${
                selected ? 'border-brand bg-brand/5' : 'border-border bg-bg-muted/40'
            }`}
        >
            <div className="text-[10px] font-medium text-text-secondary">🗂 {data.label}</div>
        </div>
    );
}

const nodeTypes: NodeTypes = { fusionNode: FusionNode, fusionGroup: FusionGroup };

interface SseFrame {
    type?: string;
    node_id?: string;
    content?: string;
    name?: string;
    message?: string;
    run_id?: string;
    seq?: number;
    replay?: boolean;
    metadata?: Record<string, unknown>;
}

interface GovEvent {
    ts: number;
    kind: string;
    nodeId: string;
    detail: string;
}

// Todo tool results render the checklist as "1. [x] step" lines — parse them
// back into display strings for the run panel. Tolerates the "(no output)"
// / "Todo list updated (N items):" wrappers.
export function parseTodoList(content: string): string[] {
    const out: string[] = [];
    for (const line of content.split('\n')) {
        const m = line.match(/^\s*\d+\.\s+(\[[ x~]\]\s+.+)$/);
        if (m) out.push(m[1].trim());
    }
    return out;
}

function CanvasInner() {
    const t = useT();
    const [graphs, setGraphs] = useState<Array<{ graph_id: string; name: string }>>([]);
    const [graphId, setGraphId] = useState('');
    const [graph, setGraph] = useState<GraphJson>({});
    const [nodes, setNodes, onNodesChangeBase] = useNodesState<Node>([]);
    const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
    const [selectedId, setSelectedId] = useState('');
    const [selectedIds, setSelectedIds] = useState<string[]>([]);
    const [selectedEdgeId, setSelectedEdgeId] = useState('');
    const [toast, setToast] = useState('');
    const [saving, setSaving] = useState(false);
    const [running, setRunning] = useState(false);
    const [govEvents, setGovEvents] = useState<GovEvent[]>([]);
    const [activeNodes, setActiveNodes] = useState<Record<string, string>>({});
    // #406: per-node token/tool-call counters. Token frames arrive per token,
    // so accumulate in a ref and flush to state on a 400 ms tick instead of
    // re-rendering the whole canvas per token.
    const [nodeStats, setNodeStats] = useState<
        Record<string, { tokens: number; toolCalls: number; status?: string }>
    >({});
    const nodeStatsRef = useRef<
        Record<string, { tokens: number; toolCalls: number; status?: string }>
    >({});
    const esRef = useRef<EventSource | null>(null);
    // #553 managed run: run_id + last-seen seq enable cancel and reconnect
    // without duplicate frames (server replays only frames past last_seq).
    const runIdRef = useRef('');
    const lastSeqRef = useRef(0);
    const retryRef = useRef(0);
    const [pins, setPins] = useState<Record<string, { output: string; ts: number }>>({});
    const [budget, setBudget] = useState<Record<string, number> | null>(null);
    // #556: variable inspector — FlowState snapshots from run SSE events
    const [flowVars, setFlowVars] = useState<Record<string, unknown>>({});
    const [pending, setPending] = useState<Array<Record<string, unknown>>>([]);
    // #557: human_input HiTL requests surfacing on the run stream
    const [humanInputs, setHumanInputs] = useState<
        Array<{ input_id: string; input_var: string; prompt: string; fields: unknown[] }>
    >([]);
    const [humanInputValue, setHumanInputValue] = useState('');
    // Plan-exit HiTL: exit_plan_mode parks the run pending operator approval
    // (planner.approve_plan_exit / planner.reject_plan_exit).
    const [planExit, setPlanExit] = useState<{ exitId: string; plan: string } | null>(null);
    // Approval memory ("don't ask again"): per-action remember scope picked
    // on the pending card; '' = one-shot (default).
    const [rememberPicks, setRememberPicks] = useState<Record<string, string>>({});
    // Optional rejection reason for the plan-exit card.
    const [planExitReason, setPlanExitReason] = useState('');
    // Model-maintained task checklist (todo_write/todo_read tool results) —
    // parsed from the numbered "[x]/[~]/[ ]" render in the tool result.
    const [todoItems, setTodoItems] = useState<string[]>([]);
    // #558: template gallery + run history (template.* / run.history_* RPCs)
    const [galleryOpen, setGalleryOpen] = useState(false);
    const [gallery, setGallery] = useState<
        Array<{
            name: string;
            description: string;
            source: string;
            flow_id?: string;
            node_count?: number;
        }>
    >([]);
    const [templateName, setTemplateName] = useState('');
    const [templateNameOpen, setTemplateNameOpen] = useState(false);
    // #605: create-new-graph entry — graph creation was API-only before this.
    const [newGraphOpen, setNewGraphOpen] = useState(false);
    const [newGraphName, setNewGraphName] = useState('');
    const [runHistoryOpen, setRunHistoryOpen] = useState(false);
    const [runHistory, setRunHistory] = useState<
        Array<{
            run_id: string;
            status: string;
            finished_at: number;
            node_status: Record<string, string>;
        }>
    >([]);
    const [diffPicks, setDiffPicks] = useState<string[]>([]);
    const [runDiff, setRunDiff] = useState<{
        nodes: Array<{ node_id: string; a: string; b: string; changed: boolean }>;
        changed_count: number;
    } | null>(null);
    // #568: NL builder — conversational graph assembly panel
    const [nlOpen, setNlOpen] = useState(false);
    const [nlMessages, setNlMessages] = useState<
        Array<{ role: 'user' | 'assistant'; text: string }>
    >([]);
    const [nlInput, setNlInput] = useState('');
    const [nlBusy, setNlBusy] = useState(false);
    const [nlTemplates, setNlTemplates] = useState<
        Array<{ name: string; description: string; source: string; flow_id?: string }>
    >([]);
    const [pendingNl, setPendingNl] = useState<{
        description: string;
        ops: Array<Record<string, unknown>>;
    } | null>(null);
    const [connectMenu, setConnectMenu] = useState<{
        x: number;
        y: number;
        from: string;
        query: string;
    } | null>(null);
    const [historyLen, setHistoryLen] = useState(0);
    const historyRef = useRef<Array<{ nodes: Node[]; edges: Edge[] }>>([]);
    const historyIndexRef = useRef(-1);
    const nodesRef = useRef<Node[]>([]);
    const edgesRef = useRef<Edge[]>([]);
    const [toolNames, setToolNames] = useState<string[]>([]);
    const [advancedOpen, setAdvancedOpen] = useState(false);
    const [rawJsonOpen, setRawJsonOpen] = useState(false);
    const [saveIssues, setSaveIssues] = useState<GraphIssue[]>([]);
    const [strictSave, setStrictSave] = useState(false);
    // #484: immutable graph version history (graph.version_list / restore).
    const [historyOpen, setHistoryOpen] = useState(false);
    const [versions, setVersions] = useState<
        Array<{ version: number; name: string; created_at: number }>
    >([]);
    // #484: test sidebar — canned input subgraph runs + last result inspection.
    const [testOpen, setTestOpen] = useState(true);
    const [testInput, setTestInput] = useState('test input');
    const [testOutput, setTestOutput] = useState<{ nodeId: string; content: string } | null>(null);
    // #406: save diff guard — card lists what changed before the write.
    const [pendingSave, setPendingSave] = useState<{
        next: GraphJson;
        added: string[];
        removed: string[];
        changed: string[];
        edgesAdded: number;
        edgesRemoved: number;
    } | null>(null);
    const { screenToFlowPosition } = useReactFlow();

    useEffect(() => {
        nodesRef.current = nodes;
    }, [nodes]);
    useEffect(() => {
        edgesRef.current = edges;
    }, [edges]);

    // N13 (#386): undo/redo — snapshot the pre-mutation graph state.
    const pushHistory = useCallback(() => {
        const hist = historyRef.current.slice(0, historyIndexRef.current + 1);
        hist.push({ nodes: nodesRef.current, edges: edgesRef.current });
        historyRef.current = hist;
        historyIndexRef.current = hist.length - 1;
        setHistoryLen(hist.length);
    }, []);

    const restoreHistory = useCallback(
        (index: number) => {
            const entry = historyRef.current[index];
            if (!entry) return;
            historyIndexRef.current = index;
            setHistoryLen(historyRef.current.length);
            setNodes(entry.nodes);
            setEdges(entry.edges);
        },
        [setNodes, setEdges]
    );

    const undo = useCallback(() => {
        if (historyIndexRef.current <= 0) return;
        restoreHistory(historyIndexRef.current - 1);
    }, [restoreHistory]);

    const redo = useCallback(() => {
        if (historyIndexRef.current >= historyRef.current.length - 1) return;
        restoreHistory(historyIndexRef.current + 1);
    }, [restoreHistory]);

    useEffect(() => {
        const onKey = (ev: KeyboardEvent) => {
            if (!(ev.metaKey || ev.ctrlKey) || ev.key.toLowerCase() !== 'z') return;
            ev.preventDefault();
            if (ev.shiftKey) redo();
            else undo();
        };
        window.addEventListener('keydown', onKey);
        return () => window.removeEventListener('keydown', onKey);
    }, [undo, redo]);

    // #552: duplicate (⌘/Ctrl+D) + copy/paste (⌘/Ctrl+C/V) for the current
    // selection. Internal clipboard only — no cross-tab clipboard writes.
    const clipboardRef = useRef<Array<FusionNodeData & { id: string; x: number; y: number }>>([]);
    const duplicateSelection = useCallback(
        (offset: number) => {
            const members = nodes.filter((n) => selectedIds.includes(n.id));
            if (members.length === 0) return;
            pushHistory();
            const idMap = new Map<string, string>();
            const clones: Node[] = members.map((m) => {
                const nid = `${(m.data as FusionNodeData).nodeType}_${Math.random()
                    .toString(36)
                    .slice(2, 6)}`;
                idMap.set(m.id, nid);
                return {
                    ...m,
                    id: nid,
                    selected: false,
                    position: { x: m.position.x + offset, y: m.position.y + offset },
                    data: { ...(m.data as FusionNodeData), label: nid },
                };
            });
            setNodes((ns) => [...ns, ...clones]);
            const memberIds = new Set(selectedIds);
            const clonedEdges: Edge[] = edges
                .filter((e) => memberIds.has(e.source) && memberIds.has(e.target))
                .map((e) => ({
                    ...e,
                    id: `e_${Math.random().toString(36).slice(2, 8)}`,
                    source: idMap.get(e.source) || e.source,
                    target: idMap.get(e.target) || e.target,
                    selected: false,
                }));
            if (clonedEdges.length > 0) setEdges((es) => [...es, ...clonedEdges]);
            return { idMap, clones };
        },
        [nodes, edges, selectedIds, setNodes, setEdges, pushHistory]
    );

    useEffect(() => {
        const onKey = (ev: KeyboardEvent) => {
            if (!(ev.metaKey || ev.ctrlKey)) return;
            const key = ev.key.toLowerCase();
            if (key === 'd') {
                ev.preventDefault();
                duplicateSelection(24);
            } else if (key === 'c') {
                const members = nodes.filter((n) => selectedIds.includes(n.id));
                clipboardRef.current = members.map((m) => ({
                    ...((m.data as FusionNodeData) || { label: '', nodeType: 'llm', config: {} }),
                    id: m.id,
                    x: m.position.x,
                    y: m.position.y,
                }));
            } else if (key === 'v') {
                const buf = clipboardRef.current;
                if (buf.length === 0) return;
                ev.preventDefault();
                pushHistory();
                const idMap = new Map<string, string>();
                const clones: Node[] = buf.map((m) => {
                    const nid = `${m.nodeType}_${Math.random().toString(36).slice(2, 6)}`;
                    idMap.set(m.id, nid);
                    return {
                        id: nid,
                        type: 'fusionNode',
                        position: { x: m.x + 32, y: m.y + 32 },
                        data: { ...m, id: undefined, label: nid } as unknown as FusionNodeData,
                    };
                });
                setNodes((ns) => [...ns, ...clones]);
                clipboardRef.current = buf.map((m) => ({
                    ...m,
                    id: idMap.get(m.id) || m.id,
                }));
            }
        };
        window.addEventListener('keydown', onKey);
        return () => window.removeEventListener('keydown', onKey);
    }, [duplicateSelection, nodes, selectedIds, setNodes, pushHistory]);

    const refreshGovernance = useCallback(async () => {
        try {
            const [b, p] = await Promise.all([
                rpc<Record<string, number>>('budget.status', {}),
                rpc<{ actions?: Array<Record<string, unknown>> }>('safety.get_pending_actions', {}),
            ]);
            setBudget(b ?? null);
            setPending(p?.actions ?? []);
        } catch (e) {
            console.warn('[canvas] governance refresh failed', e);
        }
    }, []);

    const showToast = useCallback((msg: string) => {
        setToast(msg);
        window.setTimeout(() => setToast(''), 2600);
    }, []);

    useEffect(() => {
        api.graphs()
            .then((res) => {
                setGraphs(res.data.map((g) => ({ graph_id: g.graph_id, name: g.name })));
            })
            // i18n: user-facing
            .catch(() => showToast(t('加载画布列表失败', 'Failed to load graphs')));
        rpc<{ tools?: Array<{ name: string }> }>('tool.list', {})
            .then((res) => setToolNames((res.tools || []).map((x) => x.name)))
            .catch(() => setToolNames([]));
    }, [showToast, t]);

    const loadGraph = useCallback(
        async (id: string) => {
            if (!id) return;
            try {
                const res = await rpc<{ graph?: GraphJson }>('graph.get', { graph_id: id });
                const g = res.graph || (res as unknown as GraphJson);
                const rfNodes = toRfNodes(g);
                const rfEdges = toRfEdges(g).map((e) => ({
                    ...e,
                    markerEnd: { type: MarkerType.ArrowClosed },
                }));
                setGraph(g);
                setNodes(rfNodes);
                setEdges(rfEdges);
                setGovEvents([]);
                setActiveNodes({});
                setSelectedIds([]);
                setSelectedEdgeId('');
                setSaveIssues([]);
                nodesRef.current = rfNodes;
                edgesRef.current = rfEdges;
                historyRef.current = [{ nodes: rfNodes, edges: rfEdges }];
                historyIndexRef.current = 0;
                setHistoryLen(1);
                try {
                    const raw = window.localStorage.getItem(`${PIN_KEY_PREFIX}${id}`);
                    setPins(
                        raw
                            ? (JSON.parse(raw) as Record<string, { output: string; ts: number }>)
                            : {}
                    );
                } catch {
                    setPins({});
                }
                void refreshGovernance();
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('加载工作流失败', 'Failed to load workflow')}: ${String(e)}`);
            }
        },
        [setNodes, setEdges, showToast, t, refreshGovernance]
    );

    useEffect(() => {
        try {
            const preselected = window.sessionStorage.getItem(CANVAS_GRAPH_KEY);
            if (preselected) {
                window.sessionStorage.removeItem(CANVAS_GRAPH_KEY);
                setGraphId(preselected);
                void loadGraph(preselected);
            } else {
                // #558: first visit with no graph — surface the template gallery
                setGalleryOpen(true);
                void openGallery();
            }
        } catch {
            // storage unavailable
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [loadGraph]);

    const onNodesChange = useCallback(
        (changes: NodeChange[]) => {
            onNodesChangeBase(changes);
            const selIds = changes
                .filter((c) => c.type === 'select' && c.selected && 'id' in c)
                .map((c) => (c as { id: string }).id);
            if (selIds.length > 0) {
                setSelectedEdgeId('');
                setSelectedIds((prev) => {
                    const next = new Set(prev);
                    for (const id of selIds) next.add(id);
                    return [...next];
                });
                setSelectedId(selIds[selIds.length - 1]);
            }
            const deselected = changes.filter((c) => c.type === 'select' && !c.selected);
            if (deselected.length > 0) {
                setSelectedIds((prev) => {
                    const removed = new Set(deselected.map((c) => (c as { id: string }).id));
                    return prev.filter((id) => !removed.has(id));
                });
            }
        },
        [onNodesChangeBase]
    );

    const guardConnect = useCallback(
        (c: Connection) => {
            const serverEdges = edges.map((e) => ({ source_id: e.source, target_id: e.target }));
            const check = canConnect(graph, c.source || '', c.target || '', serverEdges);
            if (!check.ok) {
                // i18n: user-facing
                showToast(`${t('连接被拒绝', 'Connection rejected')}: ${check.reason}`);
                return;
            }
            pushHistory();
            setEdges((eds) => addEdge({ ...c, markerEnd: { type: MarkerType.ArrowClosed } }, eds));
        },
        [graph, edges, setEdges, showToast, t, pushHistory]
    );

    // N13: drag from a source handle onto empty canvas opens a searchable
    // node palette; picking a type creates the node and connects it.
    const onConnectEnd = useCallback(
        (
            event: MouseEvent | TouchEvent,
            connectionState: { fromNode?: Node | null; toNode?: Node | null }
        ) => {
            if (!connectionState?.fromNode || connectionState.toNode) return;
            const point = 'clientX' in event ? event : event.changedTouches?.[0];
            if (!point) return;
            setConnectMenu({
                x: point.clientX,
                y: point.clientY,
                from: connectionState.fromNode.id,
                query: '',
            });
        },
        []
    );

    const addNodeAt = useCallback(
        (nodeType: string, position: { x: number; y: number }, connectFrom?: string) => {
            const id = `${nodeType}_${Math.random().toString(36).slice(2, 6)}`;
            const newNode: Node = {
                id,
                type: 'fusionNode',
                position,
                data: { label: id, nodeType, config: { type: nodeType, label: id } },
            };
            pushHistory();
            setNodes((ns) => [...ns, newNode]);
            if (connectFrom) {
                const serverEdges = edges.map((e) => ({
                    source_id: e.source,
                    target_id: e.target,
                }));
                const check = canConnect(graph, connectFrom, id, serverEdges);
                if (check.ok) {
                    setEdges((eds) =>
                        addEdge(
                            {
                                id: `${connectFrom}-${id}`,
                                source: connectFrom,
                                target: id,
                                markerEnd: { type: MarkerType.ArrowClosed },
                            },
                            eds
                        )
                    );
                } else {
                    showToast(
                        // i18n: user-facing
                        `${t('节点已添加但未连线', 'Node added without edge')}: ${check.reason}`
                    );
                }
            }
            return id;
        },
        [edges, graph, pushHistory, setNodes, setEdges, showToast, t]
    );

    const addNodeFromMenu = useCallback(
        (nodeType: string) => {
            if (!connectMenu) return;
            const position = screenToFlowPosition({ x: connectMenu.x, y: connectMenu.y });
            addNodeAt(nodeType, position, connectMenu.from);
            setConnectMenu(null);
        },
        [connectMenu, screenToFlowPosition, addNodeAt]
    );

    const addNode = useCallback(
        (nodeType: string) => {
            addNodeAt(nodeType, { x: 80 + Math.random() * 220, y: 80 + Math.random() * 160 });
        },
        [addNodeAt]
    );

    // #394: Langflow-style drop from the sidebar palette at the cursor position.
    const onDrop = useCallback(
        (event: React.DragEvent) => {
            event.preventDefault();
            const nodeType = event.dataTransfer.getData('fusion/node-type');
            if (!nodeType || !NODE_TYPES.includes(nodeType as (typeof NODE_TYPES)[number])) return;
            const position = screenToFlowPosition({ x: event.clientX, y: event.clientY });
            addNodeAt(nodeType, position);
        },
        [screenToFlowPosition, addNodeAt]
    );

    const selectedNode = useMemo(
        () =>
            nodes.find((n) => n.id === selectedId && n.data.nodeType !== 'group') as
                | Node<FusionNodeData>
                | undefined,
        [nodes, selectedId]
    );

    const selectedEdge = useMemo(
        () => edges.find((e) => e.id === selectedEdgeId),
        [edges, selectedEdgeId]
    );

    const updateSelectedConfig = useCallback(
        (patch: Partial<FusionNodeData>) => {
            if (!selectedId) return;
            pushHistory();
            setNodes((ns) =>
                ns.map((n) => (n.id === selectedId ? { ...n, data: { ...n.data, ...patch } } : n))
            );
        },
        [selectedId, setNodes, pushHistory]
    );

    // #393: single-field update — no history push per keystroke, only on blur
    // commit (history pushed once per edit session via commitField).
    const setFieldValue = useCallback(
        (key: string, value: unknown) => {
            if (!selectedId) return;
            setNodes((ns) =>
                ns.map((n) =>
                    n.id === selectedId
                        ? {
                              ...n,
                              data: {
                                  ...n.data,
                                  config: {
                                      ...(n.data as FusionNodeData).config,
                                      [key]: value,
                                  },
                              },
                          }
                        : n
                )
            );
        },
        [selectedId, setNodes]
    );

    const commitField = useCallback(() => {
        pushHistory();
    }, [pushHistory]);

    const removeSelected = useCallback(() => {
        if (!selectedId) return;
        pushHistory();
        setNodes((ns) => ns.filter((n) => n.id !== selectedId));
        setEdges((es) => es.filter((e) => e.source !== selectedId && e.target !== selectedId));
        setSelectedId('');
    }, [selectedId, setNodes, setEdges, pushHistory]);

    const deleteSelectedEdge = useCallback(() => {
        if (!selectedEdgeId) return;
        pushHistory();
        setEdges((es) => es.filter((e) => e.id !== selectedEdgeId));
        setSelectedEdgeId('');
    }, [selectedEdgeId, setEdges, pushHistory]);

    // #398-6c: wrap currently selected nodes in a visual group container.
    const groupSelected = useCallback(() => {
        const members = nodes.filter(
            (n) => selectedIds.includes(n.id) && (n.data as FusionNodeData).nodeType !== 'group'
        );
        if (members.length < 1) {
            // i18n: user-facing
            showToast(t('先框选要分组的节点', 'Select nodes to group first'));
            return;
        }
        const groupId = `group_${Math.random().toString(36).slice(2, 6)}`;
        const minX = Math.min(...members.map((n) => n.position.x)) - 40;
        const minY = Math.min(...members.map((n) => n.position.y)) - 56;
        const maxX = Math.max(...members.map((n) => n.position.x + 160));
        const maxY = Math.max(...members.map((n) => n.position.y + 80));
        pushHistory();
        setNodes((ns) => [
            ...ns.map((n) =>
                members.some((m) => m.id === n.id)
                    ? {
                          ...n,
                          parentId: groupId,
                          extent: 'parent' as const,
                          position: { x: n.position.x - minX, y: n.position.y - minY },
                      }
                    : n
            ),
            {
                id: groupId,
                type: 'fusionGroup',
                position: { x: minX, y: minY },
                style: { width: maxX - minX + 40, height: maxY - minY + 40 },
                data: {
                    label: groupId,
                    nodeType: 'group',
                    config: { type: 'group', label: groupId },
                },
            },
        ]);
        setSelectedIds([]);
    }, [nodes, selectedIds, setNodes, pushHistory, showToast, t]);

    const locateIssue = useCallback(
        (issue: GraphIssue) => {
            if (!issue.nodeId) return;
            setSelectedId(issue.nodeId);
            setNodes((ns) => ns.map((n) => ({ ...n, selected: n.id === issue.nodeId })));
        },
        [setNodes]
    );

    // #395: client pre-save check, then server-side validate (soft by default;
    // response issues surfaced in the save-issues panel).
    const persist = useCallback(
        async (next: GraphJson) => {
            if (!graphId) return;
            setSaving(true);
            try {
                const res = await rpc<{ issues?: string[] }>('graph.update', {
                    graph_id: graphId,
                    graph_data: next,
                    strict_validate: strictSave,
                });
                setGraph(next);
                const serverIssues = (res.issues || []).map((msg) => ({
                    nodeId: '',
                    level: (msg.startsWith('warning:') ? 'warning' : 'error') as
                        | 'warning'
                        | 'error',
                    message: msg,
                }));
                setSaveIssues(serverIssues);
                showToast(
                    serverIssues.length > 0
                        ? // i18n: user-facing
                          `${t('已保存', 'Saved')} · ${t('条校验提示', 'validation notes')}: ${serverIssues.length}`
                        : // i18n: user-facing
                          t('已保存', 'Saved')
                );
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('保存失败', 'Save failed')}: ${String(e)}`);
            } finally {
                setSaving(false);
            }
        },
        [graphId, strictSave, showToast, t]
    );

    const save = useCallback(async () => {
        if (!graphId) return;
        const raw = fromRf(graph, nodes as unknown as RfNode[], edges as unknown as RfEdge[]);
        // #554: session-injection discipline — secret-typed keys are stripped
        // from the persisted graph (defense in depth on top of the secret
        // widget never writing them into config).
        const next = stripSessionSecrets(raw);
        const local = validateGraphClient(next);
        const hard = local.filter((i) => i.level === 'error');
        if (hard.length > 0) {
            setSaveIssues(local);
            locateIssue(hard[0]);
            // i18n: user-facing
            showToast(`${t('保存被拦截', 'Save blocked')}: ${hard[0].message}`);
            return;
        }
        // #406: diff current canvas against the last saved graph; an empty diff
        // saves straight through, a non-empty one opens the diff card.
        const prevNodes = graph.nodes ?? {};
        const nextNodes = next.nodes ?? {};
        const prevIds = Object.keys(prevNodes);
        const nextIds = Object.keys(nextNodes);
        const added = nextIds.filter((id) => !(id in prevNodes));
        const removed = prevIds.filter((id) => !(id in nextNodes));
        const changed = nextIds.filter(
            (id) =>
                id in prevNodes && JSON.stringify(prevNodes[id]) !== JSON.stringify(nextNodes[id])
        );
        const keyOf = (e: { source_id: string; target_id: string; label?: string }) =>
            `${e.source_id}>${e.target_id}>${e.label ?? ''}`;
        const prevEdges = new Set((graph.edges ?? []).map(keyOf));
        const nextEdges = new Set((next.edges ?? []).map(keyOf));
        const edgesAdded = [...nextEdges].filter((k) => !prevEdges.has(k)).length;
        const edgesRemoved = [...prevEdges].filter((k) => !nextEdges.has(k)).length;
        if (!added.length && !removed.length && !changed.length && !edgesAdded && !edgesRemoved) {
            await persist(next);
            return;
        }
        setPendingSave({ next, added, removed, changed, edgesAdded, edgesRemoved });
    }, [graphId, graph, nodes, edges, persist, showToast, t, locateIssue]);

    // #396: export current graph JSON; import via file picker -> graph.create.
    const exportGraph = useCallback(async () => {
        if (!graphId) return;
        const next = fromRf(graph, nodes as unknown as RfNode[], edges as unknown as RfEdge[]);
        const blob = new Blob([JSON.stringify(next, null, 4)], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `${graph.name || graphId}.json`;
        a.click();
        URL.revokeObjectURL(url);
    }, [graphId, graph, nodes, edges]);

    const importGraph = useCallback(
        async (data: GraphJson) => {
            try {
                const res = await rpc<{ graph_id?: string }>('graph.create', {
                    name: data.name || 'imported graph',
                    description: data.description || '',
                    graph_data: data,
                });
                const newId = res.graph_id || '';
                if (newId) {
                    const refreshed = await api.graphs();
                    setGraphs(refreshed.data.map((g) => ({ graph_id: g.graph_id, name: g.name })));
                    setGraphId(newId);
                    void loadGraph(newId);
                }
                // i18n: user-facing
                showToast(t('图已导入', 'Graph imported'));
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('导入失败', 'Import failed')}: ${String(e)}`);
            }
        },
        [loadGraph, showToast, t]
    );

    // #605: create a fresh empty graph (graph.create with name only), refresh
    // the selector and load it on the canvas for editing.
    const createGraph = useCallback(
        async (name: string) => {
            try {
                const res = await rpc<{ graph_id?: string }>('graph.create', {
                    // i18n: user-facing
                    name: name || t('未命名工作流', 'Untitled workflow'),
                    description: '',
                    graph_data: {},
                });
                const newId = res.graph_id || '';
                if (!newId) throw new Error('no graph_id returned');
                const refreshed = await api.graphs();
                setGraphs(refreshed.data.map((g) => ({ graph_id: g.graph_id, name: g.name })));
                setGraphId(newId);
                void loadGraph(newId);
                // i18n: user-facing
                showToast(t('工作流已创建', 'Workflow created'));
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('创建失败', 'Create failed')}: ${String(e)}`);
            }
        },
        [loadGraph, showToast, t]
    );

    const startNewGraph = useCallback(() => {
        setNewGraphOpen(true);
        setNewGraphName('');
    }, []);

    const onImportFile = useCallback(
        (ev: React.ChangeEvent<HTMLInputElement>) => {
            const file = ev.target.files?.[0];
            if (!file) return;
            const reader = new FileReader();
            reader.onload = () => {
                try {
                    void importGraph(JSON.parse(String(reader.result)) as GraphJson);
                } catch {
                    // i18n: user-facing
                    showToast(t('JSON 解析失败', 'Invalid JSON'));
                }
            };
            reader.readAsText(file);
            ev.target.value = '';
        },
        [importGraph, showToast, t]
    );

    // #484: version history — list on open, restore reloads the canvas.
    const loadVersions = useCallback(async () => {
        if (!graphId) return;
        try {
            const res = await rpc<{
                versions: Array<{ version: number; name: string; created_at: number }>;
            }>('graph.version_list', { graph_id: graphId });
            setVersions(res.versions || []);
        } catch (e) {
            // i18n: user-facing
            showToast(`${t('版本历史加载失败', 'Version history load failed')}: ${String(e)}`);
        }
    }, [graphId, showToast, t]);

    const restoreVersion = useCallback(
        async (version: number) => {
            if (!graphId) return;
            try {
                await rpc('graph.version_restore', { graph_id: graphId, version });
                // i18n: user-facing
                showToast(t('已回滚版本', 'Version restored'));
                await loadGraph(graphId);
                await loadVersions();
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('回滚失败', 'Restore failed')}: ${String(e)}`);
            }
        },
        [graphId, loadGraph, loadVersions, showToast, t]
    );

    useEffect(() => {
        if (historyOpen) void loadVersions();
    }, [historyOpen, loadVersions]);

    const runWithStream = useCallback(
        async (opts: { fromNode?: string; onlyNode?: string; input?: string } = {}) => {
            if (!graphId || running) return;
            setRunning(true);
            setGovEvents([]);
            setActiveNodes({});
            nodeStatsRef.current = {};
            setNodeStats({});
            setFlowVars({});
            setHumanInputs([]);
            setHumanInputValue('');
            setTestOutput(null);
            runIdRef.current = '';
            lastSeqRef.current = 0;
            retryRef.current = 0;
            void refreshGovernance();
            const qs = new URLSearchParams({ input: opts.input ?? 'canvas run' });
            if (opts.fromNode) qs.set('from_node', opts.fromNode);
            if (opts.onlyNode) qs.set('only_node', opts.onlyNode);
            const breakpointNode = nodes.find((n) => (n.data as FusionNodeData).breakpoint);
            if (breakpointNode && !opts.onlyNode) qs.set('stop_after', breakpointNode.id);
            const cfgKey = standaloneApiKey();
            if (cfgKey) qs.set('api_key', cfgKey);

            const handleFrame = (raw: string) => {
                try {
                    const data = JSON.parse(raw) as SseFrame;
                    if (typeof data.seq === 'number') lastSeqRef.current = data.seq;
                    if (data.replay && data.type !== 'done') {
                        // replayed after reconnect — already rendered pre-drop
                        return;
                    }
                    if (data.type === 'run_started' && data.run_id) {
                        runIdRef.current = data.run_id;
                        return;
                    }
                    // #556: FlowState snapshots from loop/iteration/aggregator
                    // events feed the variable inspector
                    const fs = data.metadata?.flow_state;
                    if (fs && typeof fs === 'object') {
                        setFlowVars((prev) => ({ ...prev, ...(fs as Record<string, unknown>) }));
                    }
                    if (data.type === 'cancelled') {
                        setGovEvents((prev) => [
                            ...prev,
                            {
                                ts: Date.now(),
                                kind: 'cancelled',
                                nodeId: '',
                                detail: 'run canceled',
                            },
                        ]);
                        return;
                    }
                    if (data.type === 'done') {
                        esRef.current?.close();
                        setRunning(false);
                        setNodeStats({ ...nodeStatsRef.current });
                        setGovEvents((prev) => [
                            ...prev,
                            {
                                ts: Date.now(),
                                kind: 'done',
                                nodeId: '',
                                detail: data.message || 'ok',
                            },
                        ]);
                        return;
                    }
                    const kind = data.type || 'event';
                    const nodeId = data.node_id || '';
                    // #557: human_input HiTL request — surface the decision card
                    if (kind === 'safety_approval' && data.metadata?.kind === 'human_input') {
                        const m = data.metadata as Record<string, unknown>;
                        setHumanInputs((prev) => [
                            ...prev.filter((h) => h.input_id !== String(m.input_id ?? '')),
                            {
                                input_id: String(m.input_id ?? ''),
                                input_var: String(m.input_var ?? ''),
                                prompt: String(m.prompt ?? data.content ?? ''),
                                fields: Array.isArray(m.fields) ? m.fields : [],
                            },
                        ]);
                    }
                    // Plan-exit HiTL: exit_plan_mode parks pending approval;
                    // resolved events (approved/rejected/timeout) clear the card.
                    if (kind === 'plan_mode_exit') {
                        const action = String(data.metadata?.action ?? '');
                        if (action === 'pending_approval') {
                            setPlanExit({
                                exitId: String(data.metadata?.exit_id ?? ''),
                                plan: data.content || '',
                            });
                        } else {
                            setPlanExit(null);
                        }
                    }
                    // Todo checklist: the todo_write/todo_read result renders
                    // the full list as numbered "[x]/[~]/[ ]" lines.
                    if (
                        kind === 'tool_result' &&
                        (data.name === 'todo_write' || data.name === 'todo_read')
                    ) {
                        setTodoItems(parseTodoList(String(data.content || '')));
                    }
                    // #484 test sidebar: capture the last node result for inspection.
                    if (kind === 'result' && nodeId) {
                        setTestOutput({ nodeId, content: data.content || '' });
                    }
                    if (nodeId) {
                        setActiveNodes((m) => ({ ...m, [nodeId]: kind }));
                        const stats = nodeStatsRef.current[nodeId] ?? {
                            tokens: 0,
                            toolCalls: 0,
                        };
                        if (kind === 'token' || kind === 'thinking_token') stats.tokens += 1;
                        if (kind === 'tool_call') stats.toolCalls += 1;
                        if (kind === 'error' || kind === 'failed') stats.status = 'error';
                        else if (kind === 'result' || kind === 'done') stats.status = 'done';
                        nodeStatsRef.current[nodeId] = stats;
                        // N13 pin: capture node output snapshot for reuse.
                        const isPinned = nodesRef.current.some(
                            (n) => n.id === nodeId && (n.data as FusionNodeData).pinned
                        );
                        if (isPinned && (kind === 'result' || kind === 'tool_result')) {
                            const output = (data.content || '').slice(0, 4000);
                            setPins((prev) => {
                                const next = { ...prev, [nodeId]: { output, ts: Date.now() } };
                                try {
                                    window.localStorage.setItem(
                                        `${PIN_KEY_PREFIX}${graphId}`,
                                        JSON.stringify(next)
                                    );
                                } catch {
                                    // storage full/unavailable
                                }
                                return next;
                            });
                        }
                    }
                    setGovEvents((prev) =>
                        [
                            ...prev,
                            {
                                ts: Date.now(),
                                kind,
                                nodeId,
                                detail: (data.content || data.name || '').slice(0, 120),
                            },
                        ].slice(-200)
                    );
                } catch {
                    // ignore malformed frames
                }
            };

            const connect = (resume: boolean) => {
                const params = new URLSearchParams(qs);
                if (resume && runIdRef.current) {
                    params.set('resume_run_id', runIdRef.current);
                    params.set('last_seq', String(lastSeqRef.current));
                }
                const es = new EventSource(
                    `${apiBase()}/v1/graphs/${encodeURIComponent(graphId)}/execute/stream?${params.toString()}`
                );
                esRef.current = es;
                es.onmessage = (ev) => handleFrame(ev.data);
                es.onerror = () => {
                    es.close();
                    // #553: reconnect with resume instead of dying silently —
                    // server replays only frames past last_seq (no duplicates).
                    if (runIdRef.current && retryRef.current < 3) {
                        retryRef.current += 1;
                        window.setTimeout(() => connect(true), 1000 * retryRef.current);
                        return;
                    }
                    setRunning(false);
                    setGovEvents((prev) => [
                        ...prev,
                        {
                            ts: Date.now(),
                            kind: 'error',
                            nodeId: '',
                            detail: 'stream disconnected',
                        },
                    ]);
                };
            };
            connect(false);
        },
        [graphId, running, nodes, refreshGovernance]
    );

    const cancelRun = useCallback(async () => {
        const es = esRef.current;
        if (es) es.close();
        esRef.current = null;
        setRunning(false);
        setNodeStats({ ...nodeStatsRef.current });
        if (!graphId || !runIdRef.current) return;
        try {
            const cfgKey = standaloneApiKey();
            const res = await fetch(
                `${apiBase()}/v1/graphs/${encodeURIComponent(graphId)}/execute/stream/${runIdRef.current}/cancel`,
                {
                    method: 'POST',
                    headers: cfgKey ? { Authorization: `Bearer ${cfgKey}` } : undefined,
                }
            );
            if (!res.ok) throw new Error(`cancel failed: ${res.status}`);
        } catch (e) {
            setToast(e instanceof Error ? e.message : 'cancel failed');
        }
    }, [graphId]);

    useEffect(() => {
        if (!running) return;
        const timer = window.setInterval(() => void refreshGovernance(), 5000);
        return () => window.clearInterval(timer);
    }, [running, refreshGovernance]);

    // #406: coalesce per-node counter updates (token frames are per-token).
    useEffect(() => {
        if (!running) return;
        const timer = window.setInterval(() => setNodeStats({ ...nodeStatsRef.current }), 400);
        return () => window.clearInterval(timer);
    }, [running]);

    const displayNodes = useMemo(
        () =>
            Object.keys(nodeStats).length === 0
                ? nodes
                : nodes.map((n) => {
                      const s = nodeStats[n.id];
                      if (!s) return n;
                      return {
                          ...n,
                          data: {
                              ...n.data,
                              tokens: s.tokens,
                              toolCalls: s.toolCalls,
                              runStatus: s.status,
                          },
                      };
                  }),
        [nodes, nodeStats]
    );

    const runTotals = useMemo(() => {
        const values = Object.values(nodeStats);
        return {
            tokens: values.reduce((a, s) => a + s.tokens, 0),
            toolCalls: values.reduce((a, s) => a + s.toolCalls, 0),
            nodes: values.length,
        };
    }, [nodeStats]);

    const decide = useCallback(
        async (actionId: string, approve: boolean, remember?: string) => {
            try {
                const params: Record<string, unknown> = { action_id: actionId };
                // Approval memory: '' = one-shot; session|forever materializes
                // a narrow allow rule server-side.
                if (approve && remember) params.remember = remember;
                await rpc(approve ? 'safety.approve' : 'safety.reject', params);
                // i18n: user-facing
                showToast(approve ? t('已批准', 'Approved') : t('已拒绝', 'Rejected'));
                setRememberPicks((prev) => {
                    const next = { ...prev };
                    delete next[actionId];
                    return next;
                });
                void refreshGovernance();
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('审批失败', 'Approval failed')}: ${String(e)}`);
            }
        },
        [refreshGovernance, showToast, t]
    );

    // Plan-exit HiTL: approve/reject the exit_plan_mode transition. Rejection
    // keeps the run in read-only plan mode; the model refines its plan.
    const decidePlanExit = useCallback(
        async (exitId: string, approve: boolean, reason = '') => {
            try {
                const params: Record<string, unknown> = { exit_id: exitId };
                if (!approve && reason.trim()) params.reason = reason.trim();
                await rpc(
                    approve ? 'planner.approve_plan_exit' : 'planner.reject_plan_exit',
                    params
                );
                // i18n: user-facing
                showToast(
                    approve ? t('计划已批准', 'Plan approved') : t('计划已拒绝', 'Plan rejected')
                );
                setPlanExit(null);
                setPlanExitReason('');
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('审批失败', 'Approval failed')}: ${String(e)}`);
            }
        },
        [showToast, t]
    );

    // #557: answer a pending human_input node (approve with value / reject)
    const respondHumanInput = useCallback(
        async (inputId: string, approve: boolean) => {
            try {
                await rpc('human_input.respond', {
                    input_id: inputId,
                    approved: approve,
                    value: approve ? humanInputValue : '',
                    reason: approve ? '' : humanInputValue,
                });
                setHumanInputs((prev) => prev.filter((h) => h.input_id !== inputId));
                setHumanInputValue('');
                // i18n: user-facing
                showToast(approve ? t('已批准', 'Approved') : t('已拒绝', 'Rejected'));
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('审批失败', 'Approval failed')}: ${String(e)}`);
            }
        },
        [humanInputValue, showToast, t]
    );

    // #558: template gallery — builtin plan templates + saved tenant templates
    const openGallery = useCallback(async () => {
        try {
            const res = await rpc<{
                templates?: Array<{
                    name: string;
                    description: string;
                    source: string;
                    flow_id?: string;
                    node_count?: number;
                }>;
            }>('flow.template_list', {});
            setGallery(res.templates || []);
            setGalleryOpen(true);
        } catch (e) {
            // i18n: user-facing
            showToast(`${t('模板加载失败', 'Template load failed')}: ${String(e)}`);
        }
    }, [showToast, t]);

    const instantiateTemplate = useCallback(
        async (tpl: { name: string; flow_id?: string }) => {
            try {
                const res = await rpc<{ graph?: unknown }>('flow.template_instantiate', {
                    name: tpl.flow_id ? '' : tpl.name,
                    flow_id: tpl.flow_id || '',
                });
                const created = await rpc<{ graph_id?: string }>('graph.create', {
                    name: `${tpl.name}-instance`,
                    graph: res.graph,
                });
                if (created.graph_id) {
                    setGraphId(created.graph_id);
                    await loadGraph(created.graph_id);
                }
                setGalleryOpen(false);
                // i18n: user-facing
                showToast(t('模板已实例化', 'Template instantiated'));
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('实例化失败', 'Instantiate failed')}: ${String(e)}`);
            }
        },
        [loadGraph, showToast, t]
    );

    const saveAsTemplate = useCallback(async () => {
        if (!templateName.trim()) {
            // i18n: user-facing
            showToast(t('请输入模板名称', 'Template name required'));
            return;
        }
        try {
            const raw = fromRf(graph, nodes as unknown as RfNode[], edges as unknown as RfEdge[]);
            const next = stripSessionSecrets(raw);
            await rpc('flow.template_save', {
                name: templateName.trim(),
                description: next.description || '',
                graph: next,
            });
            setTemplateName('');
            setTemplateNameOpen(false);
            // i18n: user-facing
            showToast(t('已存为模板', 'Saved as template'));
        } catch (e) {
            // i18n: user-facing
            showToast(`${t('模板保存失败', 'Template save failed')}: ${String(e)}`);
        }
    }, [edges, graph, nodes, showToast, t, templateName]);

    const loadRunHistory = useCallback(async () => {
        try {
            const res = await rpc<{
                runs?: Array<{
                    run_id: string;
                    status: string;
                    finished_at: number;
                    node_status: Record<string, string>;
                }>;
            }>('run.history_list', { graph_id: graphId, limit: 20 });
            setRunHistory(res.runs || []);
            setDiffPicks([]);
            setRunDiff(null);
        } catch (e) {
            // i18n: user-facing
            showToast(`${t('运行历史加载失败', 'Run history load failed')}: ${String(e)}`);
        }
    }, [graphId, showToast, t]);

    const replayRun = useCallback(
        async (runId: string) => {
            try {
                const res = await rpc<{
                    run?: {
                        node_status?: Record<string, string>;
                        events?: Array<Record<string, unknown>>;
                    };
                }>('run.history_get', { run_id: runId });
                const run = res.run;
                if (!run) return;
                const mapped: Record<
                    string,
                    { tokens: number; toolCalls: number; status?: string }
                > = {};
                for (const [node, status] of Object.entries(run.node_status || {})) {
                    mapped[node] = { tokens: 0, toolCalls: 0, status };
                }
                nodeStatsRef.current = mapped;
                setNodeStats(mapped);
                const gov: GovEvent[] = (run.events || [])
                    .filter((e) =>
                        [
                            'hook',
                            'permission',
                            'budget',
                            'safety_approval',
                            'plan_approval',
                        ].includes(String(e.kind || e.type))
                    )
                    .map((e) => ({
                        ts: Number(e.timestamp || 0),
                        kind: String(e.kind || e.type || ''),
                        nodeId: String(e.node_id || ''),
                        detail: String(e.content || ''),
                    }));
                setGovEvents(gov);
                setActiveNodes(
                    Object.fromEntries(
                        Object.entries(run.node_status || {}).map(([n, s]) => [n, s])
                    )
                );
                // i18n: user-facing
                showToast(t('已回放历史运行', 'Run replayed'));
            } catch (e) {
                // i18n: user-facing
                showToast(`${t('回放失败', 'Replay failed')}: ${String(e)}`);
            }
        },
        [showToast, t]
    );

    const toggleDiffPick = useCallback((runId: string) => {
        setDiffPicks((prev) =>
            prev.includes(runId) ? prev.filter((r) => r !== runId) : [...prev.slice(-1), runId]
        );
    }, []);

    const diffSelectedRuns = useCallback(async () => {
        if (diffPicks.length !== 2) return;
        try {
            const res = await rpc<{
                diff?: {
                    nodes: Array<{ node_id: string; a: string; b: string; changed: boolean }>;
                    changed_count: number;
                };
            }>('run.diff', { run_a: diffPicks[0], run_b: diffPicks[1] });
            setRunDiff(res.diff || null);
        } catch (e) {
            // i18n: user-facing
            showToast(`${t('Diff 失败', 'Diff failed')}: ${String(e)}`);
        }
    }, [diffPicks, showToast, t]);

    useEffect(() => {
        if (runHistoryOpen) void loadRunHistory();
    }, [runHistoryOpen, loadRunHistory]);

    // #568: NL builder ops → canvas mutations (every batch through the undo
    // stack; destructive ops require explicit confirmation before applying).
    const applyNlOps = useCallback(
        (ops: Array<Record<string, unknown>>, confirmed = false) => {
            const destructive = ops.some((o) => o.op === 'clear_graph' || o.op === 'remove_node');
            if (destructive && !confirmed) {
                const desc = ops
                    .map((o) =>
                        o.op === 'remove_node'
                            ? // i18n: user-facing
                              `${t('删除节点', 'Delete node')} ${String(o.id)}`
                            : // i18n: user-facing
                              t('清空画布', 'Clear graph')
                    )
                    .filter((v, i, a) => a.indexOf(v) === i)
                    .join(', ');
                setPendingNl({ description: desc, ops });
                return;
            }
            pushHistory();
            for (const op of ops) {
                const kind = String(op.op || '');
                if (kind === 'add_node') {
                    const id = String(op.id || `nl_${Math.random().toString(36).slice(2, 6)}`);
                    const ntype = String(op.type || 'llm');
                    const label = String(op.label || id);
                    setNodes((ns) => [
                        ...ns,
                        {
                            id,
                            type: 'fusionNode',
                            position: {
                                x: 80 + Math.random() * 260,
                                y: 80 + Math.random() * 200,
                            },
                            data: {
                                label,
                                nodeType: ntype,
                                config: { type: ntype, label, ...(op.config as object) },
                            },
                        } as Node,
                    ]);
                } else if (kind === 'remove_node') {
                    const id = String(op.id);
                    setNodes((ns) => ns.filter((n) => n.id !== id));
                    setEdges((es) => es.filter((e) => e.source !== id && e.target !== id));
                } else if (kind === 'set_config') {
                    const id = String(op.id);
                    setNodes((ns) =>
                        ns.map((n) =>
                            n.id === id
                                ? {
                                      ...n,
                                      data: {
                                          ...n.data,
                                          config: {
                                              ...(n.data.config as object),
                                              ...(op.config as object),
                                          },
                                      },
                                  }
                                : n
                        )
                    );
                } else if (kind === 'connect') {
                    const src = String(op.source);
                    const tgt = String(op.target);
                    setEdges((es) =>
                        addEdge(
                            {
                                id: `${src}-${tgt}-${es.length}`,
                                source: src,
                                target: tgt,
                                label: op.label ? String(op.label) : undefined,
                                markerEnd: { type: MarkerType.ArrowClosed },
                            },
                            es
                        )
                    );
                } else if (kind === 'disconnect') {
                    const src = String(op.source);
                    const tgt = String(op.target);
                    setEdges((es) => es.filter((e) => !(e.source === src && e.target === tgt)));
                } else if (kind === 'clear_graph') {
                    setNodes([]);
                    setEdges([]);
                } else if (kind === 'instantiate_template') {
                    void instantiateTemplate({ name: String(op.name || '') });
                }
            }
        },
        [pushHistory, setNodes, setEdges, instantiateTemplate, t]
    );

    const sendNlPrompt = useCallback(async () => {
        const prompt = nlInput.trim();
        if (!prompt || nlBusy) return;
        setNlMessages((m) => [...m, { role: 'user', text: prompt }]);
        setNlInput('');
        setNlBusy(true);
        try {
            const raw = fromRf(graph, nodes as unknown as RfNode[], edges as unknown as RfEdge[]);
            const res = await rpc<{
                reply?: string;
                ops?: Array<Record<string, unknown>>;
                error?: string;
                details?: string[];
            }>('graph.nl_plan', {
                prompt,
                graph_json: stripSessionSecrets(raw),
                catalog: NL_CATALOG,
                templates: nlTemplates,
            });
            if (res.error) {
                setNlMessages((m) => [
                    ...m,
                    {
                        role: 'assistant',
                        text: `${res.error}${res.details ? `: ${res.details.join('; ')}` : ''}`,
                    },
                ]);
            } else {
                const ops = res.ops || [];
                setNlMessages((m) => [
                    ...m,
                    // i18n: user-facing
                    { role: 'assistant', text: res.reply || t('已应用变更', 'Applied changes') },
                ]);
                if (ops.length > 0) applyNlOps(ops);
            }
        } catch (e) {
            setNlMessages((m) => [...m, { role: 'assistant', text: String(e) }]);
        } finally {
            setNlBusy(false);
        }
    }, [nlInput, nlBusy, graph, nodes, edges, nlTemplates, applyNlOps, t]);

    // #568: template list for NL recommendations — fetched once when panel opens.
    useEffect(() => {
        if (nlOpen && nlTemplates.length === 0) {
            rpc<{
                templates?: Array<{
                    name: string;
                    description: string;
                    source: string;
                    flow_id?: string;
                }>;
            }>('flow.template_list', {})
                .then((r) => setNlTemplates(r.templates || []))
                .catch(() => {});
        }
    }, [nlOpen, nlTemplates.length]);

    useEffect(() => () => esRef.current?.close(), []);

    // #393: one generated form row per FieldSpec widget.
    const renderField = (field: FieldSpec) => {
        if (!selectedNode) return null;
        const config = selectedNode.data.config;
        const value = config[field.key] ?? field.default;
        const label = (
            <div className="text-text-secondary">
                {field.help
                    ? `${t(field.label, field.label)} (${field.help})`
                    : t(field.label, field.label)}
            </div>
        );
        if (field.widget === 'textarea') {
            return (
                <div key={field.key}>
                    {label}
                    <textarea
                        className="w-full h-20 rounded border border-border bg-bg px-2 py-1 font-mono"
                        defaultValue={String(value ?? '')}
                        onBlur={(e) => {
                            setFieldValue(field.key, e.target.value);
                            commitField();
                        }}
                    />
                </div>
            );
        }
        if (field.widget === 'number') {
            return (
                <div key={field.key}>
                    {label}
                    <input
                        type="number"
                        className="w-full rounded border border-border bg-bg px-2 py-1"
                        value={Number(value ?? 0)}
                        min={field.min}
                        max={field.max}
                        step={field.step}
                        onChange={(e) => setFieldValue(field.key, Number(e.target.value))}
                        onBlur={commitField}
                    />
                </div>
            );
        }
        if (field.widget === 'select') {
            return (
                <div key={field.key}>
                    {label}
                    <select
                        className="w-full rounded border border-border bg-bg px-2 py-1"
                        value={String(value ?? '')}
                        onChange={(e) => {
                            setFieldValue(field.key, e.target.value);
                            commitField();
                        }}
                    >
                        {(field.options || []).map((o) => (
                            <option key={o} value={o}>
                                {o || '—'}
                            </option>
                        ))}
                    </select>
                </div>
            );
        }
        if (field.widget === 'boolean') {
            return (
                <label key={field.key} className="flex items-center gap-1">
                    <input
                        type="checkbox"
                        checked={Boolean(value)}
                        onChange={(e) => {
                            setFieldValue(field.key, e.target.checked);
                            commitField();
                        }}
                    />
                    {t(field.label, field.label)}
                </label>
            );
        }
        if (field.widget === 'tags') {
            const tags = Array.isArray(value) ? (value as string[]) : [];
            return (
                <div key={field.key}>
                    {label}
                    <input
                        className="w-full rounded border border-border bg-bg px-2 py-1"
                        value={tags.join(', ')}
                        placeholder="a, b, c"
                        onBlur={(e) => {
                            const list = e.target.value
                                .split(',')
                                .map((s) => s.trim())
                                .filter(Boolean);
                            setFieldValue(field.key, list);
                            commitField();
                        }}
                    />
                </div>
            );
        }
        if (field.widget === 'kv') {
            return (
                <div key={field.key}>
                    {label}
                    <textarea
                        className="w-full h-16 rounded border border-border bg-bg px-2 py-1 font-mono"
                        defaultValue={JSON.stringify(value ?? {}, null, 4)}
                        onBlur={(e) => {
                            try {
                                const parsed = JSON.parse(e.target.value || '{}');
                                setFieldValue(field.key, parsed);
                                commitField();
                            } catch {
                                // i18n: user-facing
                                showToast(t('JSON 解析失败', 'Invalid JSON'));
                            }
                        }}
                    />
                </div>
            );
        }
        if (field.widget === 'text' && field.key === 'tool_name' && toolNames.length > 0) {
            return (
                <div key={field.key}>
                    {label}
                    <input
                        className="w-full rounded border border-border bg-bg px-2 py-1"
                        list="canvas-tool-names"
                        value={String(value ?? '')}
                        onChange={(e) => setFieldValue(field.key, e.target.value)}
                        onBlur={commitField}
                    />
                    <datalist id="canvas-tool-names">
                        {toolNames.map((name) => (
                            <option key={name} value={name} />
                        ))}
                    </datalist>
                </div>
            );
        }
        // #554: secret widget — masked input, session-only storage (never
        // written into node config, so it can never reach persisted JSON).
        if (field.widget === 'secret' || isSecretField(field.key)) {
            const held = hasSecret(selectedNode.id, field.key);
            return (
                <div key={field.key}>
                    {label}
                    <input
                        type="password"
                        className="w-full rounded border border-border bg-bg px-2 py-1"
                        placeholder={
                            held
                                ? // i18n: user-facing
                                  t('已持有（仅本次会话）', 'held (session only)')
                                : // i18n: user-facing
                                  t('仅本次会话保存', 'session only')
                        }
                        value={getSecret(selectedNode.id, field.key)}
                        onChange={(e) => {
                            setSecret(selectedNode.id, field.key, e.target.value);
                            // re-render to refresh the held-state placeholder
                            setNodes((ns) => [...ns]);
                        }}
                    />
                </div>
            );
        }
        return (
            <div key={field.key}>
                {label}
                <input
                    className="w-full rounded border border-border bg-bg px-2 py-1"
                    value={String(value ?? '')}
                    onChange={(e) => setFieldValue(field.key, e.target.value)}
                    onBlur={commitField}
                />
            </div>
        );
    };

    const basicFields = selectedNode ? fieldsForNode(selectedNode.data.nodeType, false) : [];
    const advFields = selectedNode ? fieldsForNode(selectedNode.data.nodeType, true) : [];

    return (
        <div className="flex h-full">
            <div className="w-56 border-r border-border p-3 space-y-2 overflow-y-auto">
                {/* i18n: user-facing */}
                <div className="text-sm font-medium">{t('工作流画布', 'Workflow Canvas')}</div>
                <select
                    className="w-full rounded border border-border bg-bg px-2 py-1 text-xs"
                    value={graphId}
                    onChange={(e) => {
                        if (e.target.value === '__new__') {
                            e.target.value = graphId;
                            startNewGraph();
                            return;
                        }
                        setGraphId(e.target.value);
                        void loadGraph(e.target.value);
                    }}
                >
                    {/* i18n: user-facing */}
                    <option value="">{t('选择工作流…', 'Select workflow…')}</option>
                    {graphs.map((g) => (
                        <option key={g.graph_id} value={g.graph_id}>
                            {g.name}
                        </option>
                    ))}
                    {/* i18n: user-facing */}
                    <option value="__new__">+ {t('新建工作流…', 'New workflow…')}</option>
                </select>
                {newGraphOpen ? (
                    <div className="flex gap-1">
                        <input
                            type="text"
                            className="flex-1 rounded border border-border bg-bg px-1 py-0.5 text-[10px]"
                            // i18n: user-facing
                            placeholder={t('工作流名称', 'Workflow name')}
                            value={newGraphName}
                            autoFocus
                            onChange={(e) => setNewGraphName(e.target.value)}
                            onKeyDown={(e) => {
                                if (e.key === 'Enter' && newGraphName.trim()) {
                                    setNewGraphOpen(false);
                                    void createGraph(newGraphName.trim());
                                }
                            }}
                        />
                        <button
                            type="button"
                            className="rounded bg-brand px-1.5 py-0.5 text-[10px] text-white disabled:opacity-40"
                            disabled={!newGraphName.trim()}
                            onClick={() => {
                                setNewGraphOpen(false);
                                void createGraph(newGraphName.trim());
                            }}
                        >
                            {/* i18n: user-facing */}
                            {t('创建', 'Create')}
                        </button>
                    </div>
                ) : null}
                {NODE_GROUPS.map((grp) => (
                    <div key={grp.title}>
                        <div className="text-xs text-text-secondary pt-1">
                            {t(grp.title, grp.title)}
                        </div>
                        <div className="grid grid-cols-2 gap-1">
                            {grp.entries.map((entry) => (
                                <button
                                    type="button"
                                    key={entry.type}
                                    draggable={!entry.planned}
                                    disabled={entry.planned}
                                    onDragStart={(e) => {
                                        e.dataTransfer.setData(
                                            'fusion/node-type',
                                            entry.serverType
                                        );
                                        e.dataTransfer.effectAllowed = 'copy';
                                    }}
                                    className={`rounded border px-1 py-0.5 text-[10px] ${
                                        entry.planned
                                            ? 'border-border text-text-secondary opacity-50 cursor-not-allowed'
                                            : 'border-border hover:border-brand cursor-grab'
                                    }`}
                                    onClick={() => addNode(entry.serverType)}
                                    title={
                                        entry.planned
                                            ? t(
                                                  // i18n: user-facing
                                                  '规划中（尚无服务端执行类型）',
                                                  'Planned (no server executor yet)'
                                              )
                                            : t(
                                                  // i18n: user-facing
                                                  '点击添加，或拖到画布任意位置',
                                                  'Click to add, or drag onto the canvas'
                                              )
                                    }
                                >
                                    + {entry.displayName}
                                    {entry.planned ? ' *' : ''}
                                </button>
                            ))}
                        </div>
                    </div>
                ))}
                <button
                    type="button"
                    className="w-full rounded border border-border px-2 py-1 text-[10px] disabled:opacity-40"
                    disabled={selectedIds.length === 0}
                    onClick={groupSelected}
                >
                    {/* i18n: user-facing */}🗂 {t('分组选中节点', 'Group selected nodes')}
                </button>
                <button
                    type="button"
                    className="w-full rounded bg-brand px-2 py-1 text-xs text-white disabled:opacity-50 mt-2"
                    disabled={!graphId || saving}
                    onClick={() => void save()}
                >
                    {/* i18n: user-facing */}
                    {saving ? t('保存中…', 'Saving…') : t('保存', 'Save')}
                </button>
                <label className="flex items-center gap-1 text-[10px]">
                    <input
                        type="checkbox"
                        checked={strictSave}
                        onChange={(e) => setStrictSave(e.target.checked)}
                    />
                    {/* i18n: user-facing */}
                    {t('严格校验 (错误阻止保存)', 'Strict validate (errors block save)')}
                </label>
                <button
                    type="button"
                    className="w-full rounded border border-brand px-2 py-1 text-xs text-brand disabled:opacity-50"
                    disabled={!graphId || running}
                    onClick={() => void runWithStream()}
                >
                    {/* i18n: user-facing */}
                    {running ? t('运行中…', 'Running…') : t('运行并监视', 'Run & watch')}
                </button>
                {running ? (
                    <button
                        type="button"
                        className="w-full rounded border border-red-400/60 px-2 py-1 text-xs text-red-500"
                        onClick={() => void cancelRun()}
                    >
                        {/* i18n: user-facing */}
                        {t('取消运行', 'Cancel run')}
                    </button>
                ) : null}
                <button
                    type="button"
                    className="w-full rounded border border-border px-2 py-1 text-xs text-text-secondary disabled:opacity-50"
                    disabled={!graphId || running}
                    onClick={() => {
                        // #553 Step: execute exactly one hop — stop after the
                        // first non-start node the run reaches.
                        const first = nodes.find((n) => n.type !== 'start' && n.id !== 'start');
                        if (!first) {
                            // i18n: user-facing
                            setToast(t('没有可步进的节点', 'No node to step into'));
                            return;
                        }
                        void runWithStream({ onlyNode: first.id });
                    }}
                >
                    {/* i18n: user-facing */}
                    {t('单步执行', 'Step')}
                </button>
                {runTotals.nodes > 0 ? (
                    <div className="rounded border border-border bg-bg-elevated px-2 py-1 text-[10px] text-text-secondary">
                        {/* i18n: user-facing */}
                        {t('本次运行', 'This run')}:{' '}
                        <span className="tabular-nums text-brand">{runTotals.tokens}</span> tok ·{' '}
                        <span className="tabular-nums">{runTotals.toolCalls}</span>{' '}
                        {/* i18n: user-facing */}
                        {t('工具调用', 'tool calls')} · {runTotals.nodes} {t('节点', 'nodes')}
                    </div>
                ) : null}
                <div className="flex gap-1 pt-1">
                    <button
                        type="button"
                        className="flex-1 rounded border border-border px-1 py-0.5 text-[10px] disabled:opacity-40"
                        disabled={!graphId}
                        onClick={() => void exportGraph()}
                    >
                        {/* i18n: user-facing */}⬇ {t('导出', 'Export')}
                    </button>
                    <label className="flex-1 rounded border border-border px-1 py-0.5 text-[10px] text-center cursor-pointer hover:border-brand">
                        {/* i18n: user-facing */}⬆ {t('导入', 'Import')}
                        <input
                            type="file"
                            accept=".json"
                            className="hidden"
                            onChange={onImportFile}
                        />
                    </label>
                </div>
                <button
                    type="button"
                    className="w-full rounded border border-border px-2 py-1 text-[10px] hover:border-brand"
                    onClick={() => void openGallery()}
                >
                    {/* i18n: user-facing */}▦ {t('模板库', 'Templates')}
                </button>
                <button
                    type="button"
                    className="w-full rounded border border-border px-2 py-1 text-[10px] disabled:opacity-40"
                    disabled={!graphId || saving}
                    onClick={() => setTemplateNameOpen((v) => !v)}
                >
                    {/* i18n: user-facing */}⇗ {t('存为模板', 'Save as template')}
                </button>
                {templateNameOpen ? (
                    <div className="flex gap-1">
                        <input
                            type="text"
                            className="flex-1 rounded border border-border bg-bg px-1 py-0.5 text-[10px]"
                            // i18n: user-facing
                            placeholder={t('模板名称', 'Template name')}
                            value={templateName}
                            onChange={(e) => setTemplateName(e.target.value)}
                        />
                        <button
                            type="button"
                            className="rounded bg-brand px-1.5 py-0.5 text-[10px] text-white disabled:opacity-40"
                            disabled={!graphId || saving}
                            onClick={() => void saveAsTemplate()}
                        >
                            {/* i18n: user-facing */}
                            {t('存为模板', 'Save')}
                        </button>
                    </div>
                ) : null}
                {TEMPLATES.length > 0 ? (
                    <div>
                        <div className="text-xs text-text-secondary pt-1">
                            {/* i18n: user-facing */}
                            {t('模板', 'Templates')}
                        </div>
                        <div className="space-y-0.5">
                            {TEMPLATES.map((tpl) => (
                                <button
                                    type="button"
                                    key={tpl.name}
                                    className="block w-full rounded border border-border px-1 py-0.5 text-left text-[10px] hover:border-brand"
                                    onClick={() => void importGraph(tpl.graph)}
                                >
                                    {tpl.name.replace(/\.json$/, '')}
                                </button>
                            ))}
                        </div>
                    </div>
                ) : null}
                <div className="flex gap-1 pt-1">
                    <button
                        type="button"
                        className="flex-1 rounded border border-border px-1 py-0.5 text-[10px] disabled:opacity-40"
                        disabled={historyIndexRef.current <= 0}
                        onClick={undo}
                        title="Cmd/Ctrl+Z"
                    >
                        {/* i18n: user-facing */}↶ {t('撤销', 'Undo')}
                    </button>
                    <button
                        type="button"
                        className="flex-1 rounded border border-border px-1 py-0.5 text-[10px] disabled:opacity-40"
                        disabled={historyIndexRef.current >= historyLen - 1}
                        onClick={redo}
                        title="Cmd/Ctrl+Shift+Z"
                    >
                        {/* i18n: user-facing */}↷ {t('重做', 'Redo')}
                    </button>
                </div>
                <button
                    type="button"
                    className="w-full rounded border border-border px-2 py-1 text-[10px] disabled:opacity-40"
                    disabled={!graphId}
                    onClick={() => setHistoryOpen((v) => !v)}
                >
                    {historyOpen
                        ? // i18n: user-facing
                          t('▾ 版本历史', '▾ Version history')
                        : // i18n: user-facing
                          t('▸ 版本历史', '▸ Version history')}
                </button>
                {historyOpen ? (
                    <div className="space-y-0.5">
                        {versions.length === 0 ? (
                            <div className="text-[10px] text-text-secondary">
                                {/* i18n: user-facing */}
                                {t('暂无版本记录', 'No versions recorded')}
                            </div>
                        ) : (
                            versions.map((v) => (
                                <div
                                    key={v.version}
                                    className="flex items-center gap-1 rounded border border-border px-1 py-0.5 text-[10px]"
                                >
                                    <span className="tabular-nums text-text-secondary">
                                        v{v.version}
                                    </span>
                                    <span className="flex-1 truncate text-text-secondary">
                                        {new Date(v.created_at * 1000).toLocaleString()}
                                    </span>
                                    <button
                                        type="button"
                                        className="rounded border border-border px-1 hover:border-brand"
                                        disabled={running || saving}
                                        onClick={() => void restoreVersion(v.version)}
                                    >
                                        {/* i18n: user-facing */}
                                        {t('回滚', 'Restore')}
                                    </button>
                                </div>
                            ))
                        )}
                    </div>
                ) : null}
                {/* #558: run history — list past managed runs, replay, diff two */}
                <button
                    type="button"
                    className="w-full rounded border border-border px-2 py-1 text-[10px] disabled:opacity-40"
                    disabled={!graphId}
                    onClick={() => setRunHistoryOpen((v) => !v)}
                >
                    {runHistoryOpen
                        ? // i18n: user-facing
                          t('▾ 运行历史', '▾ Run history')
                        : // i18n: user-facing
                          t('▸ 运行历史', '▸ Run history')}
                </button>
                {runHistoryOpen ? (
                    <div className="space-y-0.5">
                        {runHistory.length === 0 ? (
                            <div className="text-[10px] text-text-secondary">
                                {/* i18n: user-facing */}
                                {t('暂无历史运行', 'No archived runs')}
                            </div>
                        ) : (
                            runHistory.map((r) => (
                                <div
                                    key={r.run_id}
                                    className="rounded border border-border px-1 py-0.5 text-[10px]"
                                >
                                    <div className="flex items-center gap-1">
                                        <input
                                            type="checkbox"
                                            checked={diffPicks.includes(r.run_id)}
                                            onChange={() => toggleDiffPick(r.run_id)}
                                            // i18n: user-facing
                                            title={t('选两次做 Diff', 'Pick two to diff')}
                                        />
                                        <span
                                            className={
                                                r.status === 'completed'
                                                    ? 'text-emerald-600'
                                                    : r.status === 'failed'
                                                      ? 'text-red-500'
                                                      : 'text-amber-500'
                                            }
                                        >
                                            {r.status}
                                        </span>
                                        <span className="flex-1 truncate text-text-secondary tabular-nums">
                                            {new Date(r.finished_at * 1000).toLocaleString()}
                                        </span>
                                        <button
                                            type="button"
                                            className="rounded border border-border px-1 hover:border-brand"
                                            onClick={() => void replayRun(r.run_id)}
                                        >
                                            {/* i18n: user-facing */}
                                            {t('回放', 'Replay')}
                                        </button>
                                    </div>
                                    <div className="truncate text-text-secondary">
                                        {Object.entries(r.node_status)
                                            .map(([n, s]) => `${n}:${s}`)
                                            .join(' ')}
                                    </div>
                                </div>
                            ))
                        )}
                        {diffPicks.length === 2 ? (
                            <button
                                type="button"
                                className="w-full rounded border border-brand px-2 py-1 text-[10px] text-brand"
                                onClick={() => void diffSelectedRuns()}
                            >
                                {/* i18n: user-facing */}
                                {t('Diff 选中运行', 'Diff selected runs')}
                            </button>
                        ) : null}
                        {runDiff ? (
                            <div className="rounded border border-border px-1 py-0.5 text-[10px]">
                                <div className="text-text-secondary">
                                    {/* i18n: user-facing */}
                                    {t('变更节点', 'Changed nodes')}: {runDiff.changed_count}
                                </div>
                                {runDiff.nodes.map((row) => (
                                    <div
                                        key={row.node_id}
                                        className={
                                            row.changed ? 'text-amber-500' : 'text-text-secondary'
                                        }
                                    >
                                        {row.node_id}: {row.a || '—'} / {row.b || '—'}
                                    </div>
                                ))}
                            </div>
                        ) : null}
                    </div>
                ) : null}
                {/* #568: NL builder — describe what you want, the model edits the graph */}
                <button
                    type="button"
                    className="w-full rounded border border-border px-2 py-1 text-[10px] disabled:opacity-40"
                    onClick={() => setNlOpen((v) => !v)}
                >
                    {/* i18n: user-facing */}
                    {nlOpen ? t('▾ AI 搭建', '▾ AI Builder') : t('▸ AI 搭建', '▸ AI Builder')}
                </button>
                {nlOpen ? (
                    <div className="space-y-1">
                        <div className="max-h-40 space-y-1 overflow-auto">
                            {nlMessages.length === 0 ? (
                                <div className="text-[10px] text-text-secondary">
                                    {t(
                                        // i18n: user-facing
                                        '描述你要的流程，例如：代码仓有变更就跑 agent 审查，结果留证据，需我审批后提 PR',
                                        'Describe the flow you want, e.g. run a review agent on repo changes, keep evidence, require my approval before PR'
                                    )}
                                </div>
                            ) : (
                                nlMessages.map((m, i) => (
                                    <div
                                        key={i}
                                        className={`rounded px-1.5 py-1 text-[10px] ${
                                            m.role === 'user'
                                                ? 'bg-brand/10 text-text-primary'
                                                : 'bg-bg-elevated text-text-secondary'
                                        }`}
                                    >
                                        {m.text}
                                    </div>
                                ))
                            )}
                        </div>
                        <div className="flex gap-1">
                            <input
                                type="text"
                                className="flex-1 rounded border border-border bg-bg px-1 py-0.5 text-[10px]"
                                placeholder={t(
                                    // i18n: user-facing
                                    '用一句话描述流程…',
                                    'Describe the flow in one line…'
                                )}
                                value={nlInput}
                                onChange={(e) => setNlInput(e.target.value)}
                                onKeyDown={(e) => {
                                    if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                                        e.preventDefault();
                                        void sendNlPrompt();
                                    }
                                }}
                            />
                            <button
                                type="button"
                                className="rounded bg-brand px-1.5 py-0.5 text-[10px] text-white disabled:opacity-40"
                                disabled={nlBusy || !nlInput.trim()}
                                onClick={() => void sendNlPrompt()}
                            >
                                {/* i18n: user-facing */}
                                {nlBusy ? t('生成中…', 'Planning…') : t('生成', 'Plan')}
                            </button>
                        </div>
                    </div>
                ) : null}
            </div>
            <div className="flex-1 relative">
                <ReactFlow
                    nodes={displayNodes}
                    edges={edges}
                    nodeTypes={nodeTypes}
                    onNodesChange={onNodesChange}
                    onEdgesChange={onEdgesChange}
                    onConnect={guardConnect}
                    onConnectEnd={onConnectEnd}
                    onNodeDragStart={pushHistory}
                    onEdgeClick={(_, edge) => {
                        setSelectedEdgeId(edge.id);
                        setSelectedId('');
                    }}
                    onPaneClick={() => {
                        setSelectedEdgeId('');
                        setSelectedIds([]);
                    }}
                    onDragOver={(e) => {
                        e.preventDefault();
                        e.dataTransfer.dropEffect = 'copy';
                    }}
                    onDrop={onDrop}
                    snapToGrid
                    snapGrid={[16, 16]}
                    deleteKeyCode={['Backspace', 'Delete']}
                    multiSelectionKeyCode="Shift"
                    fitView
                >
                    <Background variant={BackgroundVariant.Dots} gap={16} size={1} />
                    <Controls />
                    <MiniMap pannable />
                </ReactFlow>
                {toast && (
                    <div className="absolute top-2 left-1/2 -translate-x-1/2 rounded bg-error px-3 py-1 text-xs text-white shadow">
                        {toast}
                    </div>
                )}
                {connectMenu && (
                    <div
                        className="absolute z-10 w-52 rounded border border-border bg-bg-elevated p-2 shadow-lg"
                        style={{ left: connectMenu.x, top: connectMenu.y }}
                    >
                        <input
                            autoFocus
                            className="mb-1 w-full rounded border border-border bg-bg px-1 py-0.5 text-xs"
                            // i18n: user-facing
                            placeholder={t('搜索节点类型…', 'Search node type…')}
                            value={connectMenu.query}
                            onChange={(e) =>
                                setConnectMenu({ ...connectMenu, query: e.target.value })
                            }
                        />
                        <div className="max-h-40 space-y-0.5 overflow-y-auto">
                            {NODE_TYPES.filter((nt) =>
                                nt.includes(connectMenu.query.trim().toLowerCase())
                            ).map((nt) => (
                                <button
                                    type="button"
                                    key={nt}
                                    className="block w-full rounded px-1 py-0.5 text-left text-[10px] hover:bg-bg-muted"
                                    onClick={() => addNodeFromMenu(nt)}
                                >
                                    + {nt}
                                </button>
                            ))}
                        </div>
                        <button
                            type="button"
                            className="mt-1 w-full rounded border border-border px-1 py-0.5 text-[10px]"
                            onClick={() => setConnectMenu(null)}
                        >
                            {/* i18n: user-facing */}
                            {t('取消', 'Cancel')}
                        </button>
                    </div>
                )}
            </div>
            <div className="w-72 border-l border-border p-3 space-y-3 overflow-y-auto">
                {/* i18n: user-facing */}
                <div className="text-sm font-medium">{t('节点检查器', 'Node Inspector')}</div>
                {selectedEdge ? (
                    <div className="space-y-2 text-xs">
                        <div className="text-text-secondary">
                            {/* i18n: user-facing */}
                            {t('边', 'Edge')} {selectedEdge.source} → {selectedEdge.target}
                        </div>
                        <div>
                            <div className="text-text-secondary">
                                {t(
                                    // i18n: user-facing
                                    '分支标签 (condition 分支名)',
                                    'Branch label (condition branch)'
                                )}
                            </div>
                            <input
                                className="w-full rounded border border-border bg-bg px-2 py-1"
                                value={String(selectedEdge.label ?? '')}
                                onBlur={(e) => {
                                    const label = e.target.value;
                                    if (label === (selectedEdge.label || '')) return;
                                    pushHistory();
                                    setEdges((es) =>
                                        es.map((e) =>
                                            e.id === selectedEdge.id
                                                ? { ...e, label: label || undefined }
                                                : e
                                        )
                                    );
                                }}
                            />
                        </div>
                        <button
                            type="button"
                            className="rounded border border-error px-2 py-1 text-error"
                            onClick={deleteSelectedEdge}
                        >
                            {/* i18n: user-facing */}
                            {t('删除边', 'Delete edge')}
                        </button>
                    </div>
                ) : selectedNode ? (
                    <div className="space-y-2 text-xs">
                        <div>
                            {/* i18n: user-facing */}
                            <div className="text-text-secondary">{t('名称', 'Label')}</div>
                            <input
                                className="w-full rounded border border-border bg-bg px-2 py-1"
                                value={selectedNode.data.label}
                                onChange={(e) => updateSelectedConfig({ label: e.target.value })}
                            />
                        </div>
                        <div>
                            {/* i18n: user-facing */}
                            <div className="text-text-secondary">{t('类型', 'Type')}</div>
                            <select
                                className="w-full rounded border border-border bg-bg px-2 py-1"
                                value={selectedNode.data.nodeType}
                                onChange={(e) =>
                                    updateSelectedConfig({
                                        nodeType: e.target.value,
                                        config: {
                                            ...selectedNode.data.config,
                                            type: e.target.value,
                                        },
                                    })
                                }
                            >
                                {NODE_TYPES.map((nt) => (
                                    <option key={nt} value={nt}>
                                        {nt}
                                    </option>
                                ))}
                            </select>
                        </div>
                        {basicFields.map(renderField)}
                        {advFields.length > 0 ? (
                            <div>
                                <button
                                    type="button"
                                    className="text-[10px] text-brand"
                                    onClick={() => setAdvancedOpen((v) => !v)}
                                >
                                    {/* i18n: user-facing */}
                                    {advancedOpen ? '▾' : '▸'} {t('高级参数', 'Advanced')}
                                </button>
                                {advancedOpen ? (
                                    <div className="space-y-2 pt-1">
                                        {advFields.map(renderField)}
                                    </div>
                                ) : null}
                            </div>
                        ) : null}
                        <div>
                            <button
                                type="button"
                                className="text-[10px] text-brand"
                                onClick={() => setRawJsonOpen((v) => !v)}
                            >
                                {/* i18n: user-facing */}
                                {rawJsonOpen ? '▾' : '▸'} {t('原始 JSON', 'Raw JSON')}
                            </button>
                            {rawJsonOpen ? (
                                <textarea
                                    className="mt-1 w-full h-40 rounded border border-border bg-bg px-2 py-1 font-mono"
                                    defaultValue={JSON.stringify(selectedNode.data.config, null, 4)}
                                    onBlur={(e) => {
                                        try {
                                            const cfg = JSON.parse(e.target.value) as ServerNode;
                                            updateSelectedConfig({ config: cfg });
                                        } catch {
                                            // i18n: user-facing
                                            showToast(t('JSON 解析失败', 'Invalid JSON'));
                                        }
                                    }}
                                />
                            ) : null}
                        </div>
                        <label className="flex items-center gap-1">
                            <input
                                type="checkbox"
                                checked={Boolean(selectedNode.data.pinned)}
                                onChange={(e) => updateSelectedConfig({ pinned: e.target.checked })}
                            />
                            {/* i18n: user-facing */}
                            {t('固定数据 (pin)', 'Pin data')}
                        </label>
                        <label className="flex items-center gap-1">
                            <input
                                type="checkbox"
                                checked={Boolean(selectedNode.data.breakpoint)}
                                onChange={(e) =>
                                    updateSelectedConfig({ breakpoint: e.target.checked })
                                }
                            />
                            {/* i18n: user-facing */}
                            {t('断点 (运行到此暂停)', 'Breakpoint (pause here)')}
                        </label>
                        {pins[selectedNode.id] ? (
                            <div className="rounded border border-border bg-bg p-1">
                                <div className="text-text-secondary">
                                    {/* i18n: user-facing */}
                                    {t('已固定输出', 'Pinned output')}
                                </div>
                                <pre className="max-h-24 overflow-auto whitespace-pre-wrap text-[9px]">
                                    {pins[selectedNode.id].output}
                                </pre>
                            </div>
                        ) : null}
                        <button
                            type="button"
                            className="w-full rounded border border-brand px-2 py-1 text-brand disabled:opacity-40"
                            disabled={running || !graphId}
                            onClick={() => void runWithStream({ fromNode: selectedNode.id })}
                        >
                            {/* i18n: user-facing */}
                            {t('从此节点重跑下游', 'Rerun downstream from here')}
                        </button>
                        <button
                            type="button"
                            className="w-full rounded border border-brand px-2 py-1 text-brand disabled:opacity-40"
                            disabled={running || !graphId}
                            onClick={() => void runWithStream({ onlyNode: selectedNode.id })}
                        >
                            {/* i18n: user-facing */}
                            {t('仅试跑此节点', 'Run this node only')}
                        </button>
                        <button
                            type="button"
                            className="rounded border border-error px-2 py-1 text-error"
                            onClick={removeSelected}
                        >
                            {/* i18n: user-facing */}
                            {t('删除节点', 'Delete node')}
                        </button>
                    </div>
                ) : (
                    <div className="text-xs text-text-secondary">
                        {/* i18n: user-facing */}
                        {t('点击节点或边以编辑', 'Click a node or edge to inspect')}
                    </div>
                )}
                <button
                    type="button"
                    className="w-full rounded border border-border px-2 py-1 text-[10px] disabled:opacity-40"
                    disabled={!graphId}
                    onClick={() => setTestOpen((v) => !v)}
                >
                    {testOpen
                        ? // i18n: user-facing
                          t('▾ 测试侧栏', '▾ Test sidebar')
                        : // i18n: user-facing
                          t('▸ 测试侧栏', '▸ Test sidebar')}
                </button>
                {testOpen ? (
                    <div className="space-y-1 rounded border border-border bg-bg-elevated p-2 text-xs">
                        <div className="text-text-secondary">
                            {/* i18n: user-facing */}
                            {t('固定输入 (canned input)', 'Canned input')}
                        </div>
                        <textarea
                            className="w-full h-16 rounded border border-border bg-bg px-2 py-1"
                            value={testInput}
                            onChange={(e) => setTestInput(e.target.value)}
                        />
                        <div className="flex gap-1">
                            <button
                                type="button"
                                className="flex-1 rounded border border-brand px-1 py-0.5 text-[10px] text-brand disabled:opacity-40"
                                disabled={running || !graphId || !selectedId}
                                title={
                                    selectedId
                                        ? selectedId
                                        : // i18n: user-facing
                                          t('先选中一个节点', 'Select a node first')
                                }
                                onClick={() =>
                                    void runWithStream({ onlyNode: selectedId, input: testInput })
                                }
                            >
                                {/* i18n: user-facing */}
                                {t('仅试跑选中节点', 'Run selected node only')}
                            </button>
                            <button
                                type="button"
                                className="flex-1 rounded border border-brand px-1 py-0.5 text-[10px] text-brand disabled:opacity-40"
                                disabled={running || !graphId || !selectedId}
                                onClick={() =>
                                    void runWithStream({ fromNode: selectedId, input: testInput })
                                }
                            >
                                {/* i18n: user-facing */}
                                {t('跑选中节点下游', 'Run downstream')}
                            </button>
                        </div>
                        <button
                            type="button"
                            className="w-full rounded border border-brand px-1 py-0.5 text-[10px] text-brand disabled:opacity-40"
                            disabled={running || !graphId}
                            onClick={() => void runWithStream({ input: testInput })}
                        >
                            {/* i18n: user-facing */}
                            {t('整图试跑', 'Run whole graph')}
                        </button>
                        {testOutput ? (
                            <div>
                                <div className="text-text-secondary">
                                    {/* i18n: user-facing */}
                                    {t('最近节点输出', 'Last node output')} · {testOutput.nodeId}
                                </div>
                                <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded border border-border bg-bg p-1 text-[10px]">
                                    {testOutput.content || '(empty)'}
                                </pre>
                            </div>
                        ) : null}
                    </div>
                ) : null}
                {saveIssues.length > 0 ? (
                    <div className="rounded border border-warning/40 bg-bg-elevated p-1 text-[10px]">
                        <div className="text-text-secondary">
                            {/* i18n: user-facing */}
                            {t('校验提示', 'Validation notes')} ({saveIssues.length})
                        </div>
                        {saveIssues.map((iss, i) => (
                            <button
                                type="button"
                                key={i}
                                className={`block w-full text-left ${iss.level === 'error' ? 'text-error' : 'text-text-secondary'}`}
                                onClick={() => locateIssue(iss)}
                            >
                                · {iss.message}
                            </button>
                        ))}
                    </div>
                ) : null}
                <div className="text-sm font-medium pt-2">
                    {/* i18n: user-facing */}
                    {t('治理事件流', 'Governance events')}
                </div>
                {budget ? (
                    <div className="rounded border border-border bg-bg-elevated px-2 py-1 text-[10px] text-text-secondary">
                        {/* i18n: user-facing */}
                        {t('预算余量', 'Budget remaining')}:{' '}
                        <span className="text-brand">{String(budget.remaining ?? '∞')}</span> /{' '}
                        {String(budget.max_tokens ?? '∞')}
                    </div>
                ) : null}
                {/* i18n: user-facing */}
                <div className="text-sm font-medium pt-2">{t('变量', 'Variables')}</div>
                {Object.keys(flowVars).length > 0 ? (
                    <div className="space-y-0.5">
                        {Object.entries(flowVars).map(([k, v]) => (
                            <div
                                key={k}
                                className="rounded border border-border bg-bg-elevated px-1.5 py-0.5 text-[10px] flex gap-1"
                            >
                                <span className="text-brand font-medium">{k}</span>
                                <span className="text-text-secondary truncate">
                                    {typeof v === 'string' ? v : JSON.stringify(v)}
                                </span>
                            </div>
                        ))}
                    </div>
                ) : (
                    <div className="text-[10px] text-text-secondary">
                        {/* i18n: user-facing */}
                        {t('运行期间显示 FlowState 快照', 'FlowState snapshots appear on run')}
                    </div>
                )}
                {pending.length > 0 ? (
                    <div className="space-y-1">
                        <div className="text-[10px] text-text-secondary">
                            {/* i18n: user-facing */}
                            {t('待审批', 'Pending approvals')} ({pending.length})
                        </div>
                        {pending.map((action, i) => {
                            const actionId = String(
                                action.action_id ?? action.id ?? action.request_id ?? `pending-${i}`
                            );
                            return (
                                <div
                                    key={actionId}
                                    className="rounded border border-warning/40 bg-bg-elevated px-1.5 py-1 text-[10px]"
                                >
                                    <div className="text-text-primary">
                                        {String(action.category ?? action.tool ?? 'action')}
                                    </div>
                                    <select
                                        className="mt-1 w-full rounded border border-border bg-bg px-1 py-0.5"
                                        value={rememberPicks[actionId] ?? ''}
                                        onChange={(e) =>
                                            setRememberPicks((prev) => ({
                                                ...prev,
                                                [actionId]: e.target.value,
                                            }))
                                        }
                                    >
                                        <option value="">
                                            {/* i18n: user-facing */}
                                            {t('仅本次', 'Ask every time')}
                                        </option>
                                        <option value="session">
                                            {/* i18n: user-facing */}
                                            {t('本会话不再询问', "Don't ask again (session)")}
                                        </option>
                                        <option value="forever">
                                            {/* i18n: user-facing */}
                                            {t('永久允许', 'Always allow')}
                                        </option>
                                    </select>
                                    <div className="mt-1 flex gap-1">
                                        <button
                                            type="button"
                                            className="rounded bg-brand px-1.5 py-0.5 text-white"
                                            onClick={() =>
                                                void decide(
                                                    actionId,
                                                    true,
                                                    rememberPicks[actionId] || undefined
                                                )
                                            }
                                        >
                                            {/* i18n: user-facing */}
                                            {t('批准', 'Approve')}
                                        </button>
                                        <button
                                            type="button"
                                            className="rounded border border-error px-1.5 py-0.5 text-error"
                                            onClick={() => void decide(actionId, false)}
                                        >
                                            {/* i18n: user-facing */}
                                            {t('拒绝', 'Deny')}
                                        </button>
                                    </div>
                                </div>
                            );
                        })}
                    </div>
                ) : null}
                {humanInputs.length > 0 ? (
                    <div className="space-y-1">
                        <div className="text-[10px] text-text-secondary">
                            {/* i18n: user-facing */}
                            {t('等待人工输入', 'Awaiting human input')} ({humanInputs.length})
                        </div>
                        {humanInputs.map((h) => (
                            <div
                                key={h.input_id}
                                className="rounded border border-brand/40 bg-bg-elevated px-1.5 py-1 text-[10px]"
                            >
                                <div className="text-text-primary">{h.prompt || h.input_var}</div>
                                <input
                                    type="text"
                                    className="mt-1 w-full rounded border border-border bg-bg px-1 py-0.5"
                                    placeholder={t(
                                        // i18n: user-facing
                                        '输入内容（拒绝时作为原因）',
                                        'Value (reason when rejecting)'
                                    )}
                                    value={humanInputValue}
                                    onChange={(e) => setHumanInputValue(e.target.value)}
                                />
                                <div className="mt-1 flex gap-1">
                                    <button
                                        type="button"
                                        className="rounded bg-brand px-1.5 py-0.5 text-white"
                                        onClick={() => void respondHumanInput(h.input_id, true)}
                                    >
                                        {/* i18n: user-facing */}
                                        {t('批准', 'Approve')}
                                    </button>
                                    <button
                                        type="button"
                                        className="rounded border border-error px-1.5 py-0.5 text-error"
                                        onClick={() => void respondHumanInput(h.input_id, false)}
                                    >
                                        {/* i18n: user-facing */}
                                        {t('拒绝', 'Reject')}
                                    </button>
                                </div>
                            </div>
                        ))}
                    </div>
                ) : null}
                {planExit ? (
                    <div className="rounded border border-brand/40 bg-bg-elevated px-1.5 py-1 text-[10px]">
                        <div className="font-medium text-brand">
                            {/* i18n: user-facing */}
                            {t(
                                '计划待批准 (exit_plan_mode)',
                                'Plan awaiting approval (exit_plan_mode)'
                            )}
                        </div>
                        <div className="mt-1 max-h-32 overflow-auto whitespace-pre-wrap text-text-secondary">
                            {planExit.plan}
                        </div>
                        <input
                            type="text"
                            className="mt-1 w-full rounded border border-border bg-bg px-1 py-0.5"
                            placeholder={t(
                                // i18n: user-facing
                                '拒绝原因（可选）',
                                'Rejection reason (optional)'
                            )}
                            value={planExitReason}
                            onChange={(e) => setPlanExitReason(e.target.value)}
                        />
                        <div className="mt-1 flex gap-1">
                            <button
                                type="button"
                                className="rounded bg-brand px-1.5 py-0.5 text-white"
                                onClick={() => void decidePlanExit(planExit.exitId, true)}
                            >
                                {/* i18n: user-facing */}
                                {t('批准计划', 'Approve plan')}
                            </button>
                            <button
                                type="button"
                                className="rounded border border-error px-1.5 py-0.5 text-error"
                                onClick={() =>
                                    void decidePlanExit(planExit.exitId, false, planExitReason)
                                }
                            >
                                {/* i18n: user-facing */}
                                {t('拒绝', 'Reject')}
                            </button>
                        </div>
                    </div>
                ) : null}
                {Object.keys(activeNodes).length > 0 && (
                    <div className="flex flex-wrap gap-1">
                        {Object.entries(activeNodes).map(([nid, kind]) => (
                            <span
                                key={nid}
                                className="rounded bg-brand/10 text-brand px-1 text-[10px]"
                                title={kind}
                            >
                                ● {nid}
                            </span>
                        ))}
                    </div>
                )}
                <div className="space-y-1 text-[10px] font-mono">
                    {govEvents.length === 0 && (
                        <div className="text-text-secondary">
                            {t(
                                // i18n: user-facing
                                '运行后显示 hook/权限/预算事件',
                                'Hook/permission/budget events appear on run'
                            )}
                        </div>
                    )}
                    {govEvents.map((ev, i) => (
                        <div key={i} className="rounded bg-bg-elevated px-1.5 py-1">
                            <span className="text-brand">{ev.kind}</span>
                            {ev.nodeId ? (
                                <span className="text-text-secondary"> @{ev.nodeId}</span>
                            ) : null}
                            {ev.detail ? (
                                <div className="text-text-secondary">{ev.detail}</div>
                            ) : null}
                        </div>
                    ))}
                </div>
                {todoItems.length > 0 ? (
                    <div className="mt-2 border-t border-border pt-2">
                        <div className="text-[11px] font-medium text-text-primary">
                            {/* i18n: user-facing */}
                            {t('任务清单 (todo)', 'Task checklist (todo)')} ({todoItems.length})
                        </div>
                        <div className="mt-1 space-y-0.5 text-[10px] text-text-secondary">
                            {todoItems.map((item, i) => (
                                <div key={i} className="whitespace-pre-wrap font-mono">
                                    {item}
                                </div>
                            ))}
                        </div>
                    </div>
                ) : null}
            </div>
            <ConfirmDialog
                open={pendingSave !== null}
                // i18n: user-facing
                title={t('保存前确认改动', 'Confirm canvas changes')}
                description={
                    pendingSave
                        ? [
                              pendingSave.added.length
                                  ? // i18n: user-facing
                                    `${t('新增节点', 'Added nodes')}: ${pendingSave.added.join(', ')}`
                                  : '',
                              pendingSave.removed.length
                                  ? // i18n: user-facing
                                    `${t('删除节点', 'Removed nodes')}: ${pendingSave.removed.join(', ')}`
                                  : '',
                              pendingSave.changed.length
                                  ? // i18n: user-facing
                                    `${t('修改节点', 'Changed nodes')}: ${pendingSave.changed.join(', ')}`
                                  : '',
                              pendingSave.edgesAdded || pendingSave.edgesRemoved
                                  ? // i18n: user-facing
                                    `${t('连线', 'Edges')}: +${pendingSave.edgesAdded} / -${pendingSave.edgesRemoved}`
                                  : '',
                          ]
                              .filter(Boolean)
                              .join(' · ')
                        : ''
                }
                // i18n: user-facing
                confirmLabel={t('确认保存', 'Save changes')}
                // i18n: user-facing
                cancelLabel={t('返回编辑', 'Back to edit')}
                onConfirm={() => {
                    const next = pendingSave?.next;
                    setPendingSave(null);
                    if (next) void persist(next);
                }}
                onCancel={() => setPendingSave(null)}
            />
            <ConfirmDialog
                open={pendingNl !== null}
                // i18n: user-facing
                title={t('确认破坏性修改', 'Confirm destructive change')}
                description={pendingNl?.description}
                danger
                onConfirm={() => {
                    const ops = pendingNl?.ops;
                    setPendingNl(null);
                    if (ops) applyNlOps(ops, true);
                }}
                onCancel={() => setPendingNl(null)}
            />
            {galleryOpen ? (
                <div
                    className="absolute inset-0 z-50 flex items-center justify-center bg-black/40"
                    onClick={() => setGalleryOpen(false)}
                >
                    <div
                        className="max-h-[70vh] w-[560px] overflow-auto rounded-xl border border-border bg-bg p-4 shadow-lg"
                        onClick={(e) => e.stopPropagation()}
                    >
                        <div className="mb-2 flex items-center justify-between">
                            <div className="text-sm text-text-primary">
                                {/* i18n: user-facing */}
                                {t('模板库', 'Template gallery')}
                            </div>
                            <button
                                type="button"
                                className="rounded border border-border px-2 py-0.5 text-xs"
                                onClick={() => setGalleryOpen(false)}
                            >
                                ✕
                            </button>
                        </div>
                        <div className="grid grid-cols-2 gap-2">
                            {gallery.length === 0 ? (
                                <div className="col-span-2 py-6 text-center text-xs text-text-secondary">
                                    {/* i18n: user-facing */}
                                    {t('暂无模板', 'No templates available')}
                                </div>
                            ) : null}
                            {gallery.map((tpl) => (
                                <button
                                    type="button"
                                    key={tpl.flow_id || tpl.name}
                                    className="rounded-lg border border-border p-2 text-left hover:border-brand"
                                    onClick={() =>
                                        void instantiateTemplate({
                                            name: tpl.name,
                                            flow_id: tpl.flow_id,
                                        })
                                    }
                                >
                                    <div className="flex items-center gap-1">
                                        <span className="text-xs text-text-primary">
                                            {tpl.name}
                                        </span>
                                        <span
                                            className={`rounded px-1 text-[9px] ${
                                                tpl.source === 'builtin'
                                                    ? 'bg-brand/10 text-brand'
                                                    : 'bg-emerald-500/10 text-emerald-600'
                                            }`}
                                        >
                                            {tpl.source === 'builtin'
                                                ? // i18n: user-facing
                                                  t('内置', 'builtin')
                                                : // i18n: user-facing
                                                  t('自定义', 'custom')}
                                        </span>
                                    </div>
                                    <div className="mt-0.5 text-[10px] text-text-secondary">
                                        {tpl.description}
                                    </div>
                                </button>
                            ))}
                        </div>
                    </div>
                </div>
            ) : null}
        </div>
    );
}

export function WorkflowCanvasPage() {
    return (
        <div className="h-[calc(100vh-4rem)]">
            <ReactFlowProvider>
                <CanvasInner />
            </ReactFlowProvider>
        </div>
    );
}
