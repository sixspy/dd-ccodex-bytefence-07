import { bytesText, flagChip, kbText, msText } from "./format.js";

export const StabilityBoard = {
  props: {
    snapshot: { type: Object, default: null },
  },
  computed: {
    flags() {
      return (this.snapshot && this.snapshot.budget) || {};
    },
    kit() {
      const snap = this.snapshot || {};
      return snap.kit || {
        state: snap.budget_green ? "green" : "amber",
        label: snap.budget_green ? "预算齐套" : "预算快照未亮绿",
        green: !!snap.budget_green,
        reasons: [],
      };
    },
    guard() {
      return (this.snapshot && this.snapshot.overlap_guard) || null;
    },
  },
  methods: { bytesText, kbText, msText, flagChip },
  template: `
    <section class="desk-panel">
      <header class="panel-head">
        <h2>内存与稳定看板</h2>
        <p>解码堆、尖峰与首包延迟；齐套绿须与堆占用、区间重叠防护同屏核对，双成脏账一律红灯。</p>
      </header>
      <div v-if="snapshot" class="perf-grid">
        <div class="perf-card">
          <h3>解码堆</h3>
          <p class="big num">{{ kbText(snapshot.decode_heap_kb) }}</p>
          <p>{{ flagChip(flags.heap_ok, '在阈内', '越阈') }}</p>
        </div>
        <div class="perf-card">
          <h3>尖峰堆</h3>
          <p class="big num">{{ kbText(snapshot.peak_heap_kb) }}</p>
          <p>{{ flagChip(flags.peak_ok, '在阈内', '越阈') }}</p>
        </div>
        <div class="perf-card">
          <h3>首包</h3>
          <p class="big num">{{ msText(snapshot.ttfb_ms) }}</p>
          <p>{{ flagChip(flags.ttfb_ok, '达标', '偏慢') }}</p>
        </div>
        <div class="perf-card kit-card" :class="'kit-card-' + kit.state">
          <h3>齐套灯（含重叠防护）</h3>
          <p class="big kit-line">
            <span :class="'kit-dot kit-' + kit.state"></span>
            {{ kit.state === 'green' ? '亮绿' : kit.state === 'amber' ? '琥珀·已拦截' : '红灯·双成' }}
          </p>
          <p class="kit-label">{{ kit.label }}</p>
          <p class="kit-reasons" v-for="(r, i) in kit.reasons" :key="i">{{ r }}</p>
        </div>
        <div class="perf-card overlap-guard-card" v-if="guard">
          <h3>区间重叠防护（bytefence-07 甲路径）</h3>
          <p class="big num">
            认领 {{ guard.accepted }} · 拒写 {{ guard.rejected }}
          </p>
          <p :class="guard.double_write_violations ? 'ovl-num-bad' : 'ovl-num-ok'">
            双成违规 {{ guard.double_write_violations }} · 冲突拦截 {{ guard.overlap_conflicts }}
          </p>
          <p class="muted">策略：先到认领，败方可见拒绝；并发对打零双成</p>
        </div>
        <p class="wide-note">已解码样本 {{ snapshot.samples_decoded }} · 拒收 {{ snapshot.rejects_count }} · 载荷 {{ bytesText(snapshot.payload_bytes) }}</p>
        <p class="wide-note muted">{{ snapshot.notes }}</p>
      </div>
      <p v-else class="muted">尚无快照</p>
    </section>
  `,
};
