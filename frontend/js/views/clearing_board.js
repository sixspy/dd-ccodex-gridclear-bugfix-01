export const clearingBoardView = `
<section class="view clearing-board" v-if="tab===0">
  <header class="view-head"><h2>出清看板</h2><p class="muted">边际电价、叠供阶梯与演算痕迹</p></header>
  <div class="toolbar">
    <select v-model.number="selectedPeriod" @change="loadPeriodBoard">
      <option v-for="p in periods" :key="p.id" :value="p.id">{{ p.trade_date }} {{ p.period_code }}</option>
    </select>
    <button class="btn accent" v-if="canDispatch" @click="doCloseGate">关申报闸</button>
    <button class="btn" v-if="canDispatch" @click="doFormalRun">正式出清</button>
    <button class="btn ghost" v-if="canDispatch" @click="doTrialRun">试算出清</button>
    <button class="btn" v-if="canDispatch" @click="doSealLatest">封存最近快照</button>
  </div>
  <div class="kpi-grid" v-if="board">
    <motion-card v-for="k in boardKpis" :key="k.label" :label="k.label" :value="k.value"/>
  </div>
  <svg class="merit-svg" viewBox="0 0 480 200" v-if="meritPolyline">
    <polyline :points="meritPolyline" fill="none" stroke="#48f2b5" stroke-width="2"/>
  </svg>
  <table class="data-table"><thead><tr><th>时间</th><th>模式</th><th>边际价</th><th>出清量</th><th>完成态（服务端）</th><th>完成戳</th><th>操作</th></tr></thead>
    <tbody><tr v-for="r in clearingRuns" :key="r.id" :class="r.completion_status === 'done' ? 'row-done' : 'row-pending'">
      <td>{{r.created_at}}</td><td>{{r.run_mode}}</td><td class="num">{{r.marginal_price}}</td><td class="num">{{r.total_cleared_mwh}}</td>
      <td><span class="pill" :class="r.completion_status === 'done' ? 'locked' : 'open'">{{ r.completion_status === 'done' ? '已完成' : '未完成' }}</span></td>
      <td>{{ r.completed_at || '—' }}</td>
      <td><button class="btn sm" v-if="canDispatch && r.run_mode === 'formal' && r.completion_status !== 'done'" @click="doMarkRunDone(r.id)">标记跑次完成</button><span v-else class="muted">—</span></td>
    </tr></tbody>
  </table>
  <p class="hint">跑次完成须先在阻塞锁页锁定对应阻塞段；未锁时服务端整笔拒写，看板不做本地完成染色。</p>
</section>`;
