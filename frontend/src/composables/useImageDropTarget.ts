import { onBeforeUnmount, ref, watch } from "vue";
import { message } from "ant-design-vue";
import { isSupportedImageUploadFile } from "@/api/upload";

function imageFilesFromList(files: Iterable<File | null>) {
  return Array.from(files).filter((file): file is File => !!file && isSupportedImageUploadFile(file));
}

export function readClipboardImageFiles(event: ClipboardEvent) {
  const clipboardItems = Array.from(event.clipboardData?.items || []);
  const itemFiles = imageFilesFromList(
    clipboardItems
      .filter((item) => item.kind === "file")
      .map((item) => item.getAsFile()),
  );
  if (itemFiles.length) return itemFiles;
  return imageFilesFromList(event.clipboardData?.files || []);
}

function pickSingleImageFile(files: File[]) {
  const images = imageFilesFromList(files);
  if (!images.length) return null;
  if (images.length > 1) {
    message.warning("一次只能上传一张图片，已使用第一张");
  }
  return images[0];
}

export function useImageDropTarget(onFile: (file: File) => void | Promise<void>) {
  const active = ref(false);
  const target = ref<HTMLElement | null>(null);
  let counter = 0;
  let unbind: (() => void) | null = null;

  function reset() {
    counter = 0;
    active.value = false;
  }

  function bind(element: HTMLElement) {
    const handleDragEnter = (event: DragEvent) => {
      if (!Array.from(event.dataTransfer?.types || []).includes("Files")) return;
      event.preventDefault();
      event.stopPropagation();
      counter += 1;
      active.value = true;
    };

    const handleDragOver = (event: DragEvent) => {
      if (!Array.from(event.dataTransfer?.types || []).includes("Files")) return;
      event.preventDefault();
      event.stopPropagation();
      if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    };

    const handleDragLeave = (event: DragEvent) => {
      if (!Array.from(event.dataTransfer?.types || []).includes("Files")) return;
      event.preventDefault();
      event.stopPropagation();
      counter = Math.max(0, counter - 1);
      if (counter === 0) active.value = false;
    };

    const handleDrop = (event: DragEvent) => {
      event.preventDefault();
      event.stopPropagation();
      reset();
      const files = Array.from(event.dataTransfer?.files || []);
      if (!files.length) return;
      const image = pickSingleImageFile(files);
      if (!image) {
        message.warning("仅支持上传图片文件");
        return;
      }
      void onFile(image);
    };

    element.addEventListener("dragenter", handleDragEnter);
    element.addEventListener("dragover", handleDragOver);
    element.addEventListener("dragleave", handleDragLeave);
    element.addEventListener("drop", handleDrop);
    return () => {
      element.removeEventListener("dragenter", handleDragEnter);
      element.removeEventListener("dragover", handleDragOver);
      element.removeEventListener("dragleave", handleDragLeave);
      element.removeEventListener("drop", handleDrop);
    };
  }

  watch(target, (element) => {
    unbind?.();
    unbind = element ? bind(element) : null;
    if (!element) reset();
  });

  function handlePaste(event: ClipboardEvent) {
    const image = pickSingleImageFile(readClipboardImageFiles(event));
    if (!image) return false;
    event.preventDefault();
    event.stopPropagation();
    void onFile(image);
    return true;
  }

  onBeforeUnmount(() => {
    unbind?.();
    unbind = null;
  });

  return { active, target, handlePaste };
}
