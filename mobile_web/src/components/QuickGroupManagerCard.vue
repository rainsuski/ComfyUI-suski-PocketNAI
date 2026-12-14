<script setup>
import { computed, onBeforeUnmount, ref } from "vue";
import AppIcon from "./AppIcon.vue";
import {
  GROUP_STATE,
  applyQuickGroupManagerAction,
  classifyGroupNodes,
  formatQuickGroupRuleError,
  normalizeQuickGroupSlotState,
  orderedVisibleGroups,
  ruleCount,
  setQuickGroupManagerOffMode,
} from "../integrations/quickGroupManager.js";

const props = defineProps({
  modelValue: { type: Object, required: true },
});

const emit = defineEmits(["update:modelValue", "error"]);

const localError = ref("");
let errorTimer = null;

const state = computed(() => normalizeQuickGroupSlotState(props.modelValue));
const visibleGroups = computed(() => orderedVisibleGroups(state.value));

function reportError(message) {
  localError.value = message;
  clearTimeout(errorTimer);
  errorTimer = setTimeout(() => {
    localError.value = "";
  }, 4500);
  emit("error", message);
}

function clearError() {
  if (localError.value) {
    localError.value = "";
    clearTimeout(errorTimer);
  }
}

onBeforeUnmount(() => {
  clearTimeout(errorTimer);
});

function statusOf(group) {
  return classifyGroupNodes(group?.nodes);
}

function statusText(status) {
  if (status === GROUP_STATE.ENABLED) return "已启用";
  if (status === GROUP_STATE.DISABLED) return state.value.offMode === "bypass" ? "已旁路" : "已静音";
  if (status === GROUP_STATE.MIXED) return "混合";
  return "空分组";
}

function rulesFor(group) {
  return ruleCount(state.value.rules, group?.id);
}

function switchOffMode(mode) {
  const result = setQuickGroupManagerOffMode(state.value, mode);
  if (!result.ok) {
    reportError(formatQuickGroupRuleError(result, state.value));
    return;
  }
  clearError();
  if (result.changed) {
    emit("update:modelValue", result.state);
  }
}

function toggleGroup(group) {
  const currentStatus = statusOf(group);
  if (currentStatus === GROUP_STATE.EMPTY) return;
  const action = currentStatus === GROUP_STATE.ENABLED ? "disable" : "enable";
  const result = applyQuickGroupManagerAction(state.value, group.id, action);
  if (!result.ok) {
    reportError(formatQuickGroupRuleError(result, state.value));
    return;
  }
  clearError();
  emit("update:modelValue", result.state);
}
</script>

<template>
  <div class="qgm-card">
    <div class="qgm-toolbar">
      <span class="qgm-summary">
        {{ visibleGroups.length ? `${visibleGroups.length} 个可控分组` : "暂无可见分组" }}
      </span>
      <div class="qgm-mode-switch" role="radiogroup" aria-label="禁用分组模式">
        <button
          type="button"
          role="radio"
          :aria-checked="state.offMode === 'mute'"
          :class="{ active: state.offMode === 'mute' }"
          @click="switchOffMode('mute')"
        >
          <AppIcon name="volumeOff" :size="12" />
          <span>静音</span>
        </button>
        <button
          type="button"
          role="radio"
          :aria-checked="state.offMode === 'bypass'"
          :class="{ active: state.offMode === 'bypass' }"
          @click="switchOffMode('bypass')"
        >
          <AppIcon name="skipForward" :size="12" />
          <span>旁路</span>
        </button>
      </div>
    </div>

    <p v-if="localError" class="qgm-error-note" role="alert">{{ localError }}</p>

    <div v-if="visibleGroups.length" class="qgm-list" role="list">
      <button
        v-for="group in visibleGroups"
        :key="group.id"
        type="button"
        class="qgm-row"
        :class="`is-${statusOf(group)}`"
        :disabled="statusOf(group) === GROUP_STATE.EMPTY"
        :aria-label="`${group.title}：${statusText(statusOf(group))}`"
        @click="toggleGroup(group)"
      >
        <span
          class="qgm-color-dot"
          :class="{ uncolored: !group.color }"
          :style="group.color ? { background: group.color } : undefined"
          aria-hidden="true"
        ></span>

        <span class="qgm-row-main">
          <span class="qgm-row-title">{{ group.title }}</span>
          <span v-if="rulesFor(group)" class="qgm-rule-badge" title="存在组间联动规则">
            <AppIcon name="link" :size="10" />
            <span>{{ rulesFor(group) }}</span>
          </span>
        </span>

        <span class="qgm-row-right">
          <span class="qgm-status-tag" :class="`is-${statusOf(group)}`">
            {{ statusText(statusOf(group)) }}
          </span>
          <span
            class="qgm-pill-switch"
            :class="{
              'is-on': statusOf(group) === GROUP_STATE.ENABLED,
              'is-mixed': statusOf(group) === GROUP_STATE.MIXED,
              'is-disabled': statusOf(group) === GROUP_STATE.EMPTY,
            }"
            aria-hidden="true"
          >
            <span class="qgm-pill-thumb"></span>
          </span>
        </span>
      </button>
    </div>

    <p v-else class="tray-empty">
      当前过滤条件下没有可控制的分组。请在 PC 端检查 Quick Group Manager 的颜色筛选或分组位置。
    </p>
  </div>
</template>