<script setup>
import { UserRound, LogOut, X } from '@lucide/vue'
import { onMounted, ref } from 'vue'

const props = defineProps({ request: Function, disabled: Boolean })
const emit = defineEmits(['changed'])
const dialog = ref(null)
const account = ref('')
const name = ref('')
const password = ref('')
const register = ref(false)
const busy = ref(false)
const error = ref('')

onMounted(async () => {
  try { account.value = (await props.request('/api/auth/me')).username }
  catch { error.value = '无法读取登录状态' }
})

async function submit(action) {
  if (busy.value || props.disabled) return
  busy.value = true
  error.value = ''
  try {
    const data = await props.request('/api/auth/' + action, {
      method: 'POST',
      body: action === 'logout' ? undefined : JSON.stringify({ username: name.value, password: password.value }),
    })
    account.value = data.username
    dialog.value.close()
    name.value = ''
    emit('changed')
  } catch (err) {
    error.value = err.message
  } finally {
    password.value = ''
    busy.value = false
  }
}
</script>


<template>
  <div class="account">
    <span class="avatar"><UserRound :size="18"/></span>
    <strong class="truncate" :title="account || '访客'">{{ account || '访客' }}</strong>
    <button v-if="account" class="icon" :disabled="disabled || busy" aria-label="退出登录" title="退出登录" @click="submit('logout')"><LogOut :size="17"/></button>
    <button v-else class="login" :disabled="disabled" @click="register = false; error = ''; dialog.showModal()">登录 / 注册</button>
    <small class="danger" v-if="error && !dialog?.open" role="alert">{{ error }}</small>
    <dialog class="modal" ref="dialog" aria-labelledby="account-title" @close="password = ''; error = ''">
      <form @submit.prevent="submit(register ? 'register' : 'login')">
        <div class="section-title">
          <h2 id="account-title">{{ register ? '注册账号' : '登录财通 Agent' }}</h2>
          <button type="button" class="icon" :disabled="busy" aria-label="关闭" @click="dialog.close()"><X/></button>
        </div>
        <p>登录或注册后，此浏览器的访客对话将归入该账号。</p>
        <label>用户名<input autofocus v-model="name" autocomplete="username" required pattern="[A-Za-z0-9_]{3,32}" placeholder="3–32 位字母、数字或下划线" /></label>
        <label>密码<input v-model="password" type="password" required minlength="10" maxlength="128" :autocomplete="register ? 'new-password' : 'current-password'" placeholder="至少 10 位" /></label>
        <small class="danger" v-if="error" role="alert">{{ error }}</small>
        <button class="primary" :disabled="busy || disabled">{{ busy ? '请稍候…' : register ? '注册并登录' : '登录' }}</button>
        <button class="login" type="button" :disabled="busy" @click="register = !register; password = ''; error = ''">{{ register ? '已有账号，去登录' : '创建账号' }}</button>
      </form>
    </dialog>
  </div>
</template>
