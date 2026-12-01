export const imbalanceView = `
<section class="view imbalance" v-if="tab===4">
  <header class="view-head"><h2>偏差考核</h2><p class="muted">草案试算与正式罚没入账 · 作废结算联剔后基数</p></header>

  <div class="assess-base" v-if="currentBase">
    <div class="kpi-card"><span class="kpi-label">有效考核基数(绿)</span>
      <span class="kpi-value">{{ currentBase.formal_base_mwh }} MWh / {{ currentBase.formal_base_rows }} 行</span></div>
    <div class="kpi-card void"><span class="kpi-label">作废剔除(红)</span>
      <span class="kpi-value">{{ currentBase.voided_base_mwh }} MWh / {{ currentBase.voided_base_rows }} 行</span></div>
    <div class="kpi-card"><span class="kpi-label">原始 formal 总量</span>
      <span class="kpi-value">{{ currentBase.gross_formal_mwh }} MWh</span></div>
    <div class="kpi-card"><span class="kpi-label">账册版本</span>
      <span class="kpi-value">v{{ currentBase.ledger_version || 0 }}</span></div>
  </div>
  <p class="hint" v-if="currentBase && currentBase.voided_base_rows>0">
    已作废结算不计入有效考核基数，仅列红口径，防止假绿。
  </p>

  <form class="inline-form" v-if="canDispatch" @submit.prevent="assessFormal">
    <select v-model.number="imbForm.period_id"><option v-for="p in periods" :key="p.id" :value="p.id">{{p.period_code}}</option></select>
    <input v-model.number="imbForm.assessed_mwh" type="number" step="0.01" placeholder="偏差电量"/>
    <input v-model.number="imbForm.penalty_yuan" type="number" step="0.01" placeholder="考核金额"/>
    <button class="btn warn">正式考核入账</button>
  </form>
  <table class="data-table">
    <thead><tr><th>时段</th><th>偏差MWh</th><th>金额</th><th>性质</th><th>时间</th></tr></thead>
    <tbody>
      <tr v-for="a in imbalanceRows" :key="a.id">
        <td>{{ a.period_code }}</td><td class="num">{{ a.assessed_mwh }}</td>
        <td class="num">{{ a.penalty_yuan }}</td><td>{{ a.assessment_kind }}</td><td>{{ a.created_at }}</td>
      </tr>
    </tbody>
  </table>
</section>`;
