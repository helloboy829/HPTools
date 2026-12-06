<script setup>
defineProps({ items: { type: Array, required: true }, label: { type: String, required: true } })
</script>

<template>
  <div class="lab-pairs">
    <div class="lab-row lab-pair-heading">
      <h3>{{ label }}</h3>
      <button class="button" type="button" @click="items.push({ name: '', value: '', sensitive: false })">添加{{ label }}</button>
    </div>
    <div v-for="(item, index) in items" :key="index" class="lab-pair">
      <input v-model="item.name" :aria-label="`${label}名称 ${index + 1}`" placeholder="名称" maxlength="256">
      <input v-model="item.value" :aria-label="`${label}值 ${index + 1}`" placeholder="值或凭据引用" autocomplete="off">
      <button class="button" type="button" :aria-label="`删除${label} ${index + 1}`" @click="items.splice(index, 1)">删除</button>
    </div>
  </div>
</template>
