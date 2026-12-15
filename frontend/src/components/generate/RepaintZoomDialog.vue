<script setup lang="ts">
import { ref } from "vue";
import {
  ClearOutlined,
  EditOutlined,
  FontSizeOutlined,
  ReloadOutlined,
} from "@ant-design/icons-vue";
import RepaintCanvas, { type RepaintMaskHistory } from "@/components/generate/RepaintCanvas.vue";

type RepaintTool = "paint" | "erase" | "rect" | "circle" | "text";

const COLOR_OPTIONS = [
  { label: "金棕", value: "#c38d36" },
  { label: "紫色", value: "#746bff" },
  { label: "青绿", value: "#2fa39b" },
  { label: "玫红", value: "#d95f8d" },
] as const;

const props = defineProps<{
  open: boolean;
  imageUrl: string;
  seedMask?: ImageData | null;
  brushSize: number;
  tool: RepaintTool;
  lineColor: string;
}>();

const emit = defineEmits<{
  "update:open": [value: boolean];
  "update:brushSize": [value: number];
  "update:tool": [value: RepaintTool];
  "update:lineColor": [value: string];
  apply: [value: RepaintMaskHistory | null];
}>();

const canvasRef = ref<{
  clearMask: () => void;
  hasDrawnMask: () => boolean;
  exportMaskImageData: () => ImageData | null;
  exportMaskHistory: () => RepaintMaskHistory | null;
  isReady: () => boolean;
  refreshLayout: () => void;
  commitPendingMask: () => void;
  undo: () => boolean;
  canUndo: () => boolean;
  redo: () => boolean;
  canRedo: () => boolean;
} | null>(null);
const canUndo = ref(false);
const canRedo = ref(false);
const closing = ref(false);

function syncHistory() {
  canUndo.value = canvasRef.value?.canUndo() ?? false;
  canRedo.value = canvasRef.value?.canRedo() ?? false;
}

function handleMaskChange() {
  syncHistory();
}

function hexToRgba(color: string, alpha: number) {
  const value = /^#[0-9a-fA-F]{6}$/.test(color) ? color : COLOR_OPTIONS[0].value;
  const r = Number.parseInt(value.slice(1, 3), 16);
  const g = Number.parseInt(value.slice(3, 5), 16);
  const b = Number.parseInt(value.slice(5, 7), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function brushPreviewStyle() {
  const size = Math.max(10, Math.min(props.brushSize, 34));
  return {
    width: `${size}px`,
    height: `${size}px`,
    background: hexToRgba(props.lineColor, 0.75),
    borderColor: hexToRgba(props.lineColor, 0.9),
    boxShadow: `0 0 0 6px ${hexToRgba(props.lineColor, 0.12)}, 0 4px 10px rgba(0, 0, 0, 0.16)`,
  };
}

function clearMask() {
  canvasRef.value?.clearMask();
  syncHistory();
}

function undoMask() {
  if (!canvasRef.value?.undo()) return;
  syncHistory();
}

function redoMask() {
  if (!canvasRef.value?.redo()) return;
  syncHistory();
}

function handleBrushSizeChange(value: number | [number, number]) {
  const next = Array.isArray(value) ? value[0] : value;
  if (typeof next !== "number") return;
  emit("update:brushSize", next);
}

function handleAfterOpen(open: boolean) {
  if (!open) return;
  canvasRef.value?.refreshLayout();
}

function confirmAndApply() {
  if (closing.value) return;
  closing.value = true;
  const canvas = canvasRef.value;
  if (canvas?.isReady()) {
    canvas.commitPendingMask();
    emit("apply", canvas.exportMaskHistory());
  }
  emit("update:open", false);
}
</script>

<template>
  <a-modal
    :open="open"
    title="放大重绘"
    centered
    :footer="null"
    :width="'fit-content'"
    :mask-closable="false"
    :keyboard="!closing"
    wrap-class-name="repaint-zoom-dialog"
    @after-open-change="handleAfterOpen"
    @cancel="confirmAndApply"
  >
    <div class="repaint-zoom-layout">
    <div class="repaint-toolbar">
      <a-tooltip title="画笔" placement="right">
        <button
          type="button"
          class="tool-btn"
          :class="{ active: tool === 'paint' }"
          @click="emit('update:tool', 'paint')"
        >
          <EditOutlined />
        </button>
      </a-tooltip>
      <a-tooltip title="擦除" placement="right">
        <button
          type="button"
          class="tool-btn"
          :class="{ active: tool === 'erase' }"
          @click="emit('update:tool', 'erase')"
        >
          <ClearOutlined />
        </button>
      </a-tooltip>
      <a-tooltip title="矩形" placement="right">
        <button
          type="button"
          class="tool-btn"
          :class="{ active: tool === 'rect' }"
          @click="emit('update:tool', 'rect')"
        >
          <svg viewBox="0 0 24 24" class="shape-tool-icon" aria-hidden="true">
            <rect x="5" y="6" width="14" height="12" rx="2.5" />
          </svg>
        </button>
      </a-tooltip>
      <a-tooltip title="圆形" placement="right">
        <button
          type="button"
          class="tool-btn"
          :class="{ active: tool === 'circle' }"
          @click="emit('update:tool', 'circle')"
        >
          <svg viewBox="0 0 24 24" class="shape-tool-icon" aria-hidden="true">
            <circle cx="12" cy="12" r="6.5" />
          </svg>
        </button>
      </a-tooltip>
      <a-tooltip title="文字" placement="right">
        <button
          type="button"
          class="tool-btn"
          :class="{ active: tool === 'text' }"
          @click="emit('update:tool', 'text')"
        >
          <FontSizeOutlined />
        </button>
      </a-tooltip>
      <div class="toolbar-divider" />
      <div class="toolbar-slider">
        <a-slider
          vertical
          :value="brushSize"
          :min="12"
          :max="60"
          class="brush-slider"
          @update:value="handleBrushSizeChange"
        />
      </div>
      <div class="brush-preview" :style="brushPreviewStyle()" />
      <div class="repaint-color-group">
        <a-tooltip v-for="color in COLOR_OPTIONS" :key="color.value" :title="color.label" placement="right">
          <button
            type="button"
            class="repaint-color-chip"
            :class="{ active: lineColor === color.value }"
            :style="{ '--repaint-color': color.value }"
            @click="emit('update:lineColor', color.value)"
          >
            <span class="repaint-color-chip-swatch" />
          </button>
        </a-tooltip>
      </div>
      <div class="toolbar-divider" />
      <a-tooltip title="清空选区" placement="right">
        <button type="button" class="tool-btn" @click="clearMask">
          <ReloadOutlined />
        </button>
      </a-tooltip>
      <a-tooltip title="后退" placement="right">
        <button type="button" class="tool-btn" :disabled="!canUndo" @click="undoMask">
          <svg viewBox="0 0 24 24" class="tool-btn-icon" aria-hidden="true">
            <path d="M10 7 5 12l5 5" />
            <path d="M6 12h7a6 6 0 0 1 6 6" />
          </svg>
        </button>
      </a-tooltip>
      <a-tooltip title="前进" placement="right">
        <button type="button" class="tool-btn" :disabled="!canRedo" @click="redoMask">
          <svg viewBox="0 0 24 24" class="tool-btn-icon" aria-hidden="true">
            <path d="m14 7 5 5-5 5" />
            <path d="M18 12h-7a6 6 0 0 0-6 6" />
          </svg>
        </button>
      </a-tooltip>
    </div>
    <div class="repaint-zoom-stage">
      <RepaintCanvas
        ref="canvasRef"
        enlarged
        :image-url="imageUrl"
        :seed-mask="seedMask"
        :brush-size="brushSize"
        :tool="tool"
        :line-color="lineColor"
        @mask-change="handleMaskChange"
      />
    </div>
    </div>
    <div class="repaint-zoom-footer">
      <button type="button" class="repaint-zoom-confirm" @click="confirmAndApply">确认</button>
    </div>
  </a-modal>
</template>

<style scoped lang="scss">
.repaint-zoom-layout {
  display: flex;
  align-items: center;
  flex: 0 0 auto;
  gap: 10px;
  min-height: 0;
}

.repaint-zoom-stage {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  min-width: 0;
  min-height: 0;
}

.repaint-zoom-footer {
  display: flex;
  justify-content: flex-end;
  flex: 0 0 auto;
  padding-top: 8px;
}

.repaint-zoom-confirm {
  min-width: 96px;
  height: 38px;
  padding: 0 20px;
  border: none;
  border-radius: 999px;
  background: var(--theme-accent, #6d6cff);
  color: var(--theme-accent-contrast, #fff);
  font-size: 14px;
  font-weight: 700;
  cursor: pointer;

  &:hover {
    background: color-mix(in srgb, var(--theme-accent, #6d6cff) 88%, white 12%);
  }
}

.repaint-toolbar {
  flex: 0 0 auto;
  align-self: center;
  width: 72px;
  max-height: calc(100vh - 140px);
  margin: 0;
  padding: 8px 6px;
  border-radius: 22px;
  border: 1px solid rgba(255, 255, 255, 0.08);
  background: linear-gradient(180deg, rgba(46, 46, 52, 0.96), rgba(34, 34, 38, 0.96));
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  box-shadow: 0 12px 24px rgba(0, 0, 0, 0.18);
  overflow: hidden;
}

.tool-btn {
  flex: 0 0 auto;
  width: 32px;
  height: 32px;
  border: 1px solid transparent;
  border-radius: 50%;
  background: rgba(255, 255, 255, 0.06);
  color: rgba(255, 255, 255, 0.9);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 18px;
  cursor: pointer;

  &:hover:not(:disabled) {
    background: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.12);
  }

  &.active {
    background: linear-gradient(180deg, rgba(116, 107, 255, 0.9), rgba(95, 91, 240, 0.9));
    color: #fff;
    border-color: rgba(170, 167, 255, 0.38);
  }

  &:disabled {
    opacity: 0.35;
    cursor: not-allowed;
  }
}

.tool-btn-icon,
.shape-tool-icon {
  width: 16px;
  height: 16px;
  stroke: currentColor;
  stroke-width: 1.9;
  stroke-linecap: round;
  stroke-linejoin: round;
  fill: none;
  flex-shrink: 0;
}

.toolbar-divider {
  width: 28px;
  height: 1px;
  background: rgba(255, 255, 255, 0.12);
  flex: 0 0 auto;
}

.toolbar-slider {
  display: flex;
  justify-content: center;
  flex: 1 1 36px;
  width: 100%;
  min-height: 28px;
  max-height: 88px;
}

.brush-preview {
  flex: 0 0 auto;
  min-width: 10px;
  min-height: 10px;
  max-width: 34px;
  max-height: 34px;
  border-radius: 50%;
  border: 1px solid rgba(255, 255, 255, 0.56);
}

.repaint-color-group {
  display: grid;
  grid-template-columns: repeat(2, 24px);
  gap: 6px;
  justify-content: center;
}

.repaint-color-chip {
  width: 24px;
  height: 24px;
  padding: 0;
  border: 1px solid rgba(255, 255, 255, 0.14);
  border-radius: 50%;
  background: rgba(255, 255, 255, 0.06);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;

  &.active {
    border-color: rgba(255, 255, 255, 0.38);
    box-shadow: 0 0 0 2px rgba(255, 255, 255, 0.12);
  }
}

.repaint-color-chip-swatch {
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--repaint-color);
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.2);
}

.brush-slider {
  height: 100%;
  min-height: 0;
  margin: 0;

  :deep(.ant-slider-rail) {
    width: 8px;
    background: rgba(255, 255, 255, 0.2);
    border-radius: 999px;
  }

  :deep(.ant-slider-track) {
    width: 8px;
    background: #6d6cff;
    border-radius: 999px;
  }

  :deep(.ant-slider-handle) {
    width: 22px;
    height: 22px;
    border: none;
    background: transparent;
    box-shadow: none;

    &::after {
      width: 22px;
      height: 22px;
      border-color: #6d6cff;
      background: #fff;
      box-shadow: 0 4px 12px rgba(57, 56, 138, 0.32);
    }
  }
}
</style>

<style lang="scss">
.repaint-zoom-dialog {
  overflow: hidden;

  .ant-modal {
    top: 8px;
    width: fit-content !important;
    max-width: calc(100vw - 16px);
    padding-bottom: 0;
    margin-inline: auto;
  }

  .ant-modal-content {
    display: flex;
    flex-direction: column;
    height: auto;
    max-height: calc(100vh - 16px);
    padding: 12px 16px 12px;
    overflow: hidden;
  }

  .ant-modal-header {
    margin-bottom: 8px;
    padding: 0;
  }

  .ant-modal-body {
    display: flex;
    flex: 0 0 auto;
    flex-direction: column;
    min-height: 0;
    overflow: hidden;
    padding: 0;
  }
}
</style>
