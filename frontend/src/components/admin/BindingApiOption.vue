<script setup lang="ts">
import { AimOutlined } from "@ant-design/icons-vue";

defineProps<{
  label: string;
}>();

const emit = defineEmits<{
  locate: [];
}>();

function stopSelect(event: MouseEvent) {
  event.preventDefault();
  event.stopPropagation();
}

function locate(event: MouseEvent) {
  stopSelect(event);
  emit("locate");
}
</script>

<template>
  <span class="binding-api-option">
    <span class="binding-api-option-label">{{ label }}</span>
    <button
      type="button"
      class="binding-api-option-locate"
      title="定位到该接口"
      @mousedown="stopSelect"
      @click="locate"
    >
      <AimOutlined />
    </button>
  </span>
</template>

<style scoped>
.binding-api-option {
  display: block;
  min-width: 0;
  padding-right: 22px;
}

.binding-api-option-label {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.binding-api-option-locate {
  position: absolute;
  top: 50%;
  right: 8px;
  display: none;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: inherit;
  cursor: pointer;
  transform: translateY(-50%);
}

.ant-select-item-option-active .binding-api-option-locate,
.ant-select-item-option:hover .binding-api-option-locate {
  display: inline-flex;
}

.binding-api-option-locate:hover {
  background: rgba(255, 255, 255, 0.22);
}
</style>
