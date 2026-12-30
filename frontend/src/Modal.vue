<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'
defineProps<{ title: string; wide?: boolean; busy?: boolean }>()
const emit = defineEmits<{ close: [] }>()
const dialog = ref<HTMLDialogElement>()
onMounted(() => dialog.value?.showModal())
</script>

<template>
  <dialog ref="dialog" :aria-label="title" :class="{ wide }"
    @cancel.prevent="!busy && emit('close')" @click.self="!busy && emit('close')">
    <div class="modal-body">
      <header class="row modal-head">
        <h2>{{ title }}</h2>
        <button type="button" class="icon" aria-label="关闭" :disabled="busy" @click="emit('close')"><X /></button>
      </header>
      <section class="modal-content"><slot /></section>
      <footer v-if="$slots.footer" class="row modal-footer"><slot name="footer" /></footer>
    </div>
  </dialog>
</template>
