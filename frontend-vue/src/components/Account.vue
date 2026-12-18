<script setup>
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
    <span>{{ account || '访客' }}</span>
    <button v-if="account" :disabled="disabled || busy" @click="submit('logout')">退出登录</button>
    <button v-else :disabled="disabled" @click="error = ''; dialog.showModal()">登录 / 注册</button>
    <small v-if="error && !dialog?.open" role="alert">{{ error }}</small>
    <dialog ref="dialog" aria-labelledby="account-title" @close="password = ''; error = ''">
      <form @submit.prevent="submit(register ? 'register' : 'login')">
        <h2 id="account-title">{{ register ? '注册账号' : '登录财通Agent' }}</h2>
        <span>登录或注册后，此浏览器的访客对话将归入该账号。</span>
        <label>用户名<input v-model="name" autocomplete="username" required pattern="[A-Za-z0-9_]{3,32}" placeholder="3–32 位字母、数字或下划线" /></label>
        <label>密码<input v-model="password" type="password" required minlength="10" maxlength="128" :autocomplete="register ? 'new-password' : 'current-password'" placeholder="至少 10 位" /></label>
        <small v-if="error" role="alert">{{ error }}</small>
        <button class="primary-button" :disabled="busy">{{ register ? '注册并登录' : '登录' }}</button>
        <div>
          <button type="button" :disabled="busy" @click="register = !register; error = ''">{{ register ? '已有账号，去登录' : '创建账号' }}</button>
          <button type="button" :disabled="busy" @click="dialog.close()">取消</button>
        </div>
      </form>
    </dialog>
  </div>
</template>

<style scoped>
.account, form div { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; overflow-wrap:anywhere }
button:not(.primary-button) { border:none; background:transparent; color:inherit; text-decoration:underline; padding:4px }
dialog { border:0; border-radius:18px; padding:26px; width:min(390px,92vw); color:#172033 }
dialog::backdrop { background:#10203399 }
form, label { display:grid; gap:14px }
label { gap:6px }
h2 { margin:0 }
form span { color:#53667a; font-size:14px; line-height:1.6 }
input { font:inherit; padding:12px; border:1px solid #bbc9d8; border-radius:9px; width:100%; min-width:0 }
form small { color:#b42318 }
</style>
