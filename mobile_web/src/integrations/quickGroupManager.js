/** 移动端 QuickGroupManager 纯状态与联动规则引擎（对齐 PC 原版 model/runtime）。 */

export const GROUP_MODE = Object.freeze({ ALWAYS: 0, NEVER: 2, BYPASS: 4 });
export const GROUP_STATE = Object.freeze({
    ENABLED: "enabled",
    DISABLED: "disabled",
    MIXED: "mixed",
    EMPTY: "empty",
});

const ACTIONS = new Set(["enable", "disable"]);
const VALID_MODES = new Set([GROUP_MODE.ALWAYS, GROUP_MODE.NEVER, GROUP_MODE.BYPASS]);

function normalizeColor(value) {
    return typeof value === "string" && value.trim() ? value.trim().toLowerCase() : null;
}

function normalizeFilter(raw) {
    const colors = [...new Set((Array.isArray(raw?.colors) ? raw.colors : []).map(normalizeColor).filter(Boolean))];
    const customColors = [...new Set((Array.isArray(raw?.customColors) ? raw.customColors : []).map(normalizeColor).filter(Boolean))];
    return {
        mode: raw?.mode === "selected" ? "selected" : "all",
        colors,
        customColors,
        includeUncolored: Boolean(raw?.includeUncolored),
    };
}

function normalizeRulePhase(raw) {
    const phase = {};
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return phase;
    for (const [targetId, action] of Object.entries(raw)) {
        if (ACTIONS.has(action)) phase[String(targetId)] = action;
    }
    return phase;
}

function normalizeRules(raw) {
    const rules = {};
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return rules;
    for (const [sourceId, value] of Object.entries(raw)) {
        const enable = normalizeRulePhase(value?.enable);
        const disable = normalizeRulePhase(value?.disable);
        if (Object.keys(enable).length || Object.keys(disable).length) {
            rules[String(sourceId)] = { enable, disable };
        }
    }
    return rules;
}

function normalizeGroupNodes(rawNodes) {
    if (!Array.isArray(rawNodes)) return [];
    const seen = new Set();
    const nodes = [];
    for (const item of rawNodes) {
        if (!item || item.id == null) continue;
        const id = String(item.id);
        if (!id || seen.has(id)) continue;
        seen.add(id);
        const modeNum = Number(item.mode);
        const mode = VALID_MODES.has(modeNum) ? modeNum : GROUP_MODE.ALWAYS;
        nodes.push({ id, mode });
    }
    return nodes;
}

function normalizeGroups(rawGroups) {
    if (!Array.isArray(rawGroups)) return [];
    const seen = new Set();
    const groups = [];
    for (const raw of rawGroups) {
        if (!raw || raw.id == null) continue;
        const id = String(raw.id);
        if (!id || seen.has(id)) continue;
        seen.add(id);
        groups.push({
            id,
            title: String(raw.title || "").trim() || "未命名分组",
            color: normalizeColor(raw.color),
            nodes: normalizeGroupNodes(raw.nodes),
        });
    }
    return groups;
}

export function normalizeQuickGroupSlotState(raw) {
    const source = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
    return {
        version: 1,
        offMode: source.offMode === "bypass" ? "bypass" : "mute",
        filter: normalizeFilter(source.filter),
        groupOrder: [...new Set((Array.isArray(source.groupOrder) ? source.groupOrder : []).map(String))],
        rules: normalizeRules(source.rules),
        groups: normalizeGroups(source.groups),
    };
}

export function cloneQuickGroupSlotState(raw) {
    return normalizeQuickGroupSlotState(JSON.parse(JSON.stringify(raw || {})));
}

export function groupMatchesFilter(group, filter) {
    if (filter?.mode !== "selected") return true;
    const color = normalizeColor(group?.color);
    return color ? (filter.colors || []).includes(color) : Boolean(filter.includeUncolored);
}

export function reconcileGroupOrder(order, groups) {
    const ids = groups.map((group) => String(group.id));
    const live = new Set(ids);
    const result = [];
    for (const id of Array.isArray(order) ? order.map(String) : []) {
        if (!result.includes(id)) result.push(id);
    }
    for (const id of ids) {
        if (!result.includes(id)) result.push(id);
    }
    return [...result.filter((id) => live.has(id)), ...result.filter((id) => !live.has(id))];
}

export function orderedVisibleGroups(rawState) {
    const state = normalizeQuickGroupSlotState(rawState);
    const order = reconcileGroupOrder(state.groupOrder, state.groups);
    const rank = new Map(order.map((id, index) => [id, index]));
    return state.groups
        .filter((group) => groupMatchesFilter(group, state.filter))
        .sort((a, b) => (rank.get(String(a.id)) ?? Number.MAX_SAFE_INTEGER) - (rank.get(String(b.id)) ?? Number.MAX_SAFE_INTEGER));
}

export function classifyGroupNodes(nodes) {
    if (!Array.isArray(nodes) || nodes.length === 0) return GROUP_STATE.EMPTY;
    const modes = nodes.map((node) => Number(node?.mode ?? GROUP_MODE.ALWAYS));
    if (modes.every((mode) => mode === GROUP_MODE.ALWAYS)) return GROUP_STATE.ENABLED;
    if (modes.every((mode) => mode === GROUP_MODE.NEVER || mode === GROUP_MODE.BYPASS)) return GROUP_STATE.DISABLED;
    return GROUP_STATE.MIXED;
}

export function ruleCount(rules, groupId) {
    const rule = rules?.[String(groupId)];
    return Object.keys(rule?.enable || {}).length + Object.keys(rule?.disable || {}).length;
}

function outgoing(rules, scopedIds, groupId, action) {
    if (!scopedIds.has(String(groupId))) return [];
    return Object.entries(rules?.[String(groupId)]?.[action] || {}).map(([targetId, targetAction]) => [
        String(targetId),
        targetAction,
    ]);
}

function vertexKey(groupId, action) {
    return `${String(groupId)}\u0000${action}`;
}

export function planLinkageCascade({ sourceId, action, rules, scopedIds, knownIds }) {
    const scope = new Set([...scopedIds].map(String));
    const known = new Set([...knownIds].map(String));
    const assignments = new Map();
    const queue = [[String(sourceId), action]];
    const expanded = new Set();

    while (queue.length) {
        const [groupId, desired] = queue.shift();
        if (!known.has(groupId)) return { ok: false, code: "missing", groupId };
        const previous = assignments.get(groupId);
        if (previous && previous !== desired) return { ok: false, code: "conflict", groupId };
        assignments.set(groupId, desired);
        const key = vertexKey(groupId, desired);
        if (expanded.has(key)) continue;
        expanded.add(key);
        for (const next of outgoing(rules, scope, groupId, desired)) queue.push(next);
    }
    return { ok: true, assignments };
}

export function planNodeModeChanges(assignments, groupsById, offMode) {
    const nodeModes = new Map();
    for (const [groupId, action] of assignments) {
        const group = groupsById.get(String(groupId));
        if (!group) return { ok: false, code: "missing", groupId };
        if (!Array.isArray(group.nodes) || group.nodes.length === 0) return { ok: false, code: "empty", groupId };
        const mode = action === "enable" ? GROUP_MODE.ALWAYS : offMode === "bypass" ? GROUP_MODE.BYPASS : GROUP_MODE.NEVER;
        for (const member of group.nodes) {
            const previous = nodeModes.get(member.id);
            if (previous != null && previous !== mode) return { ok: false, code: "nodeConflict", groupId };
            nodeModes.set(member.id, mode);
        }
    }
    return { ok: true, nodeModes };
}

function applyNodeModesToState(state, nodeModes, nextOffMode = null) {
    const next = cloneQuickGroupSlotState(state);
    if (nextOffMode === "mute" || nextOffMode === "bypass") {
        next.offMode = nextOffMode;
    }
    for (const group of next.groups) {
        for (const member of group.nodes) {
            if (nodeModes.has(member.id)) {
                member.mode = nodeModes.get(member.id);
            }
        }
    }
    return next;
}

export function applyQuickGroupManagerAction(rawState, sourceId, action) {
    const state = normalizeQuickGroupSlotState(rawState);
    const groupsById = new Map(state.groups.map((group) => [String(group.id), group]));
    const scope = new Set(
        state.groups.filter((group) => groupMatchesFilter(group, state.filter)).map((group) => String(group.id)),
    );
    const cascade = planLinkageCascade({
        sourceId,
        action,
        rules: state.rules,
        scopedIds: scope,
        knownIds: groupsById.keys(),
    });
    if (!cascade.ok) return cascade;

    const plan = planNodeModeChanges(cascade.assignments, groupsById, state.offMode);
    if (!plan.ok) return plan;

    return {
        ok: true,
        state: applyNodeModesToState(state, plan.nodeModes),
        changedNodes: plan.nodeModes.size,
    };
}

export function setQuickGroupManagerOffMode(rawState, offMode) {
    if (offMode !== "mute" && offMode !== "bypass") {
        return { ok: false, code: "invalidMode" };
    }
    const state = normalizeQuickGroupSlotState(rawState);
    if (state.offMode === offMode) {
        return { ok: true, changed: false, state };
    }
    const groupsById = new Map(state.groups.map((group) => [String(group.id), group]));
    const scoped = state.groups.filter((group) => groupMatchesFilter(group, state.filter));
    const assignments = new Map(
        scoped
            .filter((group) => classifyGroupNodes(group.nodes) === GROUP_STATE.DISABLED)
            .map((group) => [String(group.id), "disable"]),
    );
    const plan = planNodeModeChanges(assignments, groupsById, offMode);
    if (!plan.ok) return plan;

    return {
        ok: true,
        changed: true,
        state: applyNodeModesToState(state, plan.nodeModes, offMode),
    };
}

export function formatQuickGroupRuleError(result, rawState) {
    const groups = Array.isArray(rawState?.groups) ? rawState.groups : [];
    const target = groups.find((group) => String(group.id) === String(result?.groupId));
    const name = target?.title || `分组 ${result?.groupId ?? ""}`;
    switch (result?.code) {
        case "conflict":
            return `联动规则冲突：「${name}」同时被要求开启和关闭`;
        case "nodeConflict":
            return `节点冲突：「${name}」与其他联动分组共享了节点`;
        case "missing":
            return `联动规则指向的分组不存在（${name}）`;
        case "empty":
            return `联动规则指向的「${name}」内没有节点`;
        case "invalidMode":
            return "无效的禁用模式";
        default:
            return "分组状态切换失败";
    }
}