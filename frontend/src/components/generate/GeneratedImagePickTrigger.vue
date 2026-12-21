<script setup lang="ts">
defineProps<{
  active?: boolean;
}>();

const emit = defineEmits<{
  pick: [];
}>();
</script>

<template>
  <div class="generated-image-pick" :class="{ 'is-picking': active }">
    <slot />
    <div class="generated-image-pick-row">
      <button
        type="button"
        class="generated-image-pick-btn"
        :class="{ active }"
        @click.stop="emit('pick')"
      >
        {{ active ? "点击可取消" : "从已生成图片中选择" }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.generated-image-pick {
  position: relative;
}

.generated-image-pick:hover :deep(.source-upload-empty),
.generated-image-pick.is-picking :deep(.source-upload-empty) {
  transform: none;
}

.generated-image-pick-row {
  position: absolute;
  left: 16px;
  right: 16px;
  bottom: 16px;
  z-index: 2;
  opacity: 0;
  visibility: hidden;
  pointer-events: none;
}

.generated-image-pick:hover .generated-image-pick-row,
.generated-image-pick:focus-within .generated-image-pick-row,
.generated-image-pick.is-picking .generated-image-pick-row {
  opacity: 1;
  visibility: visible;
  pointer-events: auto;
}

.generated-image-pick-btn {
  width: 100%;
  min-height: 36px;
  padding: 8px 12px;
  border-radius: 12px;
  border: 1px dashed var(--theme-panel-border-strong);
  background: var(--theme-panel-bg);
  color: var(--theme-title);
  font-size: 13px;
  font-weight: 650;
  line-height: 1.2;
  cursor: pointer;
}

.generated-image-pick-btn:hover,
.generated-image-pick-btn.active {
  border-color: var(--theme-accent);
  color: var(--theme-accent-text);
  background: color-mix(in srgb, var(--theme-accent) 8%, var(--theme-panel-bg));
}

@media (hover: none) {
  .generated-image-pick-row {
    opacity: 1;
    visibility: visible;
    pointer-events: auto;
  }
}
</style>
