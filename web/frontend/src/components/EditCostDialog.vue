<template>
    <el-dialog
        :model-value="visible"
        :title="`编辑持仓${currentStock ? ' - ' + currentStock.name : ''}`"
        width="500px"
        @close="onClose"
    >
        <el-form label-width="100px">
            <!-- Stock selector -->
            <el-form-item label="股票">
                <el-input v-if="props.stock" :model-value="`${props.stock.ts_code}  ${props.stock.name}`" disabled />
                <StockSearch
                    v-else
                    mode="holdings"
                    :holdings-list="holdingsList"
                    v-model="selectedStock"
                    placeholder="搜索持仓股票…"
                />
            </el-form-item>
            <template v-if="currentStock">
                <el-form-item label="当前数量">
                    <el-input :model-value="`${currentStock.quantity} 股`" disabled />
                </el-form-item>
                <el-form-item label="当前成本价">
                    <el-input :model-value="`¥${currentStock.cost?.toFixed(4) || 0}`" disabled />
                </el-form-item>
                <el-divider>修改为</el-divider>
                <el-form-item label="持仓数量">
                    <el-input-number
                        v-model="form.quantity"
                        :step="100"
                        :min="0"
                        :precision="0"
                        style="width: 100%"
                        @change="onQtyChange"
                    />
                    <div style="color: var(--text-secondary); font-size: 12px; margin-top: 4px;">
                        直接修改持仓数量（不影响交易记录）
                    </div>
                </el-form-item>
                <el-form-item label="成本价">
                    <el-input-number
                        v-model="form.cost_price"
                        :precision="4"
                        :step="0.01"
                        style="width: 100%"
                        @change="onPriceChange"
                    />
                </el-form-item>
                <el-form-item label="总成本">
                    <el-input-number
                        v-model="form.total_cost"
                        :precision="3"
                        :step="100"
                        style="width: 100%"
                        @change="onTotalCostChange"
                    />
                    <div style="color: var(--text-secondary); font-size: 12px; margin-top: 4px;">
                        按成本价 × 数量参考值: ¥{{ (exactUnitCost * form.quantity).toFixed(3) }}
                    </div>
                </el-form-item>
            </template>
        </el-form>
        <template #footer>
            <el-button @click="onClose" :disabled="submitting">取消</el-button>
            <el-button type="primary" :loading="submitting" :disabled="!currentStock || submitting" @click="handleSubmit">确认修改</el-button>
        </template>
    </el-dialog>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import api from '../api'
import { ElMessage } from 'element-plus'
import { useAccountStore } from '../stores/account'
import { storeToRefs } from 'pinia'
import StockSearch from './StockSearch.vue'

const props = defineProps<{
    visible: boolean
    stock?: any
    holdingsList?: any[]
}>()
const emit = defineEmits(['update:visible', 'success'])

const store = useAccountStore()
const { currentAccountId } = storeToRefs(store)

const selectedStock = ref<any>(null)
const currentStock = computed(() => selectedStock.value || props.stock || null)

const form = ref({ quantity: 0, cost_price: 0, total_cost: 0 })
// 保留未舍入的单位成本精度（如 200 股、总成本 0.004 元 -> 0.00002），仅改股数时避免被 4 位显示成本价 0.0000 抹零
const exactUnitCost = ref(0)
const submitting = ref(false)

const initFormFromStock = (stock: any) => {
    const cost = Number(stock.cost ?? 0)
    const qty = Number(stock.quantity ?? 0)
    const rawTotal = stock.total_cost != null ? Number(stock.total_cost) : Number((cost * qty).toFixed(3))
    const total = Number.isFinite(rawTotal) ? rawTotal : Number((cost * qty).toFixed(3))
    exactUnitCost.value = qty > 0 ? total / qty : (Number.isFinite(cost) ? cost : 0)
    form.value = { quantity: qty, cost_price: cost, total_cost: total }
}

watch(() => props.visible, (val) => {
    if (val && props.stock) {
        initFormFromStock(props.stock)
    }
    if (!val) {
        selectedStock.value = null
    }
})

watch(selectedStock, (stock) => {
    if (stock) initFormFromStock(stock)
})

// 区分股数变更与用户主动改价：仅改股数时（含临时经过 0 再改为新股数）始终沿用未舍入的 exactUnitCost，避免 0.004 元小额总成本被抹零
const onQtyChange = () => {
    const qty = Number(form.value.quantity) || 0
    if (qty === 0) {
        form.value.cost_price = 0
        form.value.total_cost = 0
        return
    }
    const newTotal = Number((exactUnitCost.value * qty).toFixed(3))
    form.value.total_cost = newTotal
    form.value.cost_price = Number((newTotal / qty).toFixed(4))
}

const onPriceChange = () => {
    const qty = Number(form.value.quantity) || 0
    const price = Number(form.value.cost_price) || 0
    exactUnitCost.value = price
    if (qty === 0) {
        form.value.total_cost = 0
        return
    }
    form.value.total_cost = Number((price * qty).toFixed(3))
}

const onTotalCostChange = () => {
    const qty = Number(form.value.quantity) || 0
    if (qty === 0) {
        form.value.total_cost = 0
        form.value.cost_price = 0
        exactUnitCost.value = 0
        return
    }
    const total = Number(form.value.total_cost) || 0
    exactUnitCost.value = total / qty
    form.value.cost_price = Number((total / qty).toFixed(4))
}

const onClose = () => {
    if (submitting.value) return
    selectedStock.value = null
    emit('update:visible', false)
}

const handleSubmit = async () => {
    if (submitting.value) return
    if (!currentAccountId.value || !currentStock.value) return
    submitting.value = true
    try {
        const res = await api.put(
            `/api/holdings/${currentAccountId.value}/${currentStock.value.ts_code}/cost`,
            {
                cost_price: form.value.cost_price,
                total_cost: form.value.total_cost,
                quantity: form.value.quantity
            }
        )
        if (res.data.status === 'success') {
            ElMessage.success('持仓已更新！')
            emit('update:visible', false)
            emit('success')
        } else {
            ElMessage.error(res.data.message || '修改失败')
        }
    } catch (e: any) {
        ElMessage.error(e.response?.data?.detail || '修改请求失败')
    } finally {
        submitting.value = false
    }
}
</script>
