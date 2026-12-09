import { request } from "./api.js";
import { shortTime } from "./format.js";

/**
 * 切口 7 / bytefence-07 / SMP-OVERLAP-07 的「区间重叠拒写面」。
 * 当班选定路径甲（先到认领，败方可见拒绝）；本组件只呈现甲路径的单选结局，
 * 不提供乙路径的草稿裁定入口，避免两边语义混用。
 */
export const OverlapDesk = {
  props: {
    sessionCode: { type: String, default: "" },
    refreshTick: { type: Number, default: 0 },
  },
  emits: ["changed", "verdict"],
  data() {
    return {
      scenario: null,
      board: null,
      verdicts: [],
      stress: null,
      busyLeg: "",
      stressBusy: false,
      error: "",
    };
  },
  watch: {
    refreshTick() {
      this.loadBoard();
    },
    sessionCode() {
      this.loadBoard();
    },
  },
  mounted() {
    this.loadScenario();
    this.loadBoard();
  },
  methods: {
    shortTime,
    async loadScenario() {
      try {
        this.scenario = await request("/api/fence/codec/overlap-regions/scenario", {
          token: this.tokenHeader(),
        });
      } catch (err) {
        this.error = err.message;
      }
    },
    async loadBoard() {
      if (!this.sessionCode) {
        return;
      }
      try {
        this.board = await request(
          `/api/fence/codec/overlap-regions/board?session_code=${encodeURIComponent(this.sessionCode)}`,
          { token: this.tokenHeader() },
        );
      } catch (err) {
        this.error = err.message;
      }
    },
    tokenHeader() {
      try {
        return sessionStorage.getItem("fence_token") || "";
      } catch (_err) {
        return "";
      }
    },
    async postLeg(decl) {
      if (!this.sessionCode) {
        this.error = "请先选择解码会话";
        return null;
      }
      this.busyLeg = decl.declaration_id;
      this.error = "";
      try {
        const verdict = await request("/api/fence/codec/overlap-regions/block", {
          method: "POST",
          token: this.tokenHeader(),
          body: { session_code: this.sessionCode, hex_body: decl.hex },
        });
        this.verdicts.unshift(verdict);
        if (this.verdicts.length > 6) {
          this.verdicts.length = 6;
        }
        this.$emit("verdict", verdict);
        await this.loadBoard();
        this.$emit("changed");
        return verdict;
      } catch (err) {
        this.error = err.message;
        return null;
      } finally {
        this.busyLeg = "";
      }
    },
    async runLeg(index) {
      if (!this.scenario) {
        await this.loadScenario();
      }
      const decl = this.scenario.declarations[index];
      await this.postLeg(decl);
    },
    async runScenario() {
      if (!this.scenario) {
        await this.loadScenario();
      }
      this.verdicts = [];
      const a = await this.postLeg(this.scenario.declarations[0]);
      const b = await this.postLeg(this.scenario.declarations[1]);
      if (a && b) {
        this.$emit("verdict", {
          detail: `SMP-OVERLAP-07 复现完成：甲 ${a.accepted ? "认领成功" : "未认领"}，乙 ${
            b.accepted ? "误双成！" : "已被可见拒绝"
          }；正式区净增须为 1`,
        });
      }
    },
    async runStress() {
      if (!this.sessionCode) {
        this.error = "请先选择解码会话（压测建议选 DEC-2508B 乙台会话）";
        return;
      }
      this.stressBusy = true;
      this.error = "";
      try {
        this.stress = await request("/api/fence/codec/overlap-regions/stress", {
          method: "POST",
          token: this.tokenHeader(),
          body: { session_code: this.sessionCode, intervals: 16, contenders: 8 },
        });
        await this.loadBoard();
        this.$emit("changed");
      } catch (err) {
        this.error = err.message;
      } finally {
        this.stressBusy = false;
      }
    },
    kitClass(state) {
      return `kit-dot kit-${state || "green"}`;
    },
    statusChip(status) {
      return { accepted: "ovl-chip ok", rejected: "ovl-chip bad", invalid: "ovl-chip warn" }[status] || "ovl-chip";
    },
    decisionText(d) {
      return {
        first_claim_wins: "先到认领",
        overlap_rejected: "重叠拒写",
        invalid_declaration: "声明无效",
      }[d] || d;
    },
  },
  template: `
    <section class="desk-panel overlap-desk">
      <header class="panel-head">
        <h2>区间重叠拒写面 · bytefence-07</h2>
        <p>SMP-OVERLAP-07：两段声明同圈一片字节区间；终态须三面同时达标——拒写可见、正式册仅净增一笔、齐套灯不假绿。</p>
      </header>

      <div class="ovl-policy-bar">
        <span class="ovl-path-badge">当班选定 · 路径甲</span>
        <span class="ovl-policy-text">先到认领（first-claim-wins）：赢家净增一笔入正式记录册；败方当场拒写并留痕，不进草稿待裁、不双计。路径乙本刀不启用。</span>
        <span v-if="board" :class="kitClass(board.kit.state)"></span>
        <span v-if="board" class="ovl-kit-label">{{ board.kit.label }}</span>
      </div>

      <div class="ovl-scenario">
        <div class="ovl-scenario-meta" v-if="scenario">
          <p class="num">样本 {{ scenario.sample_code }} · 区间 {{ scenario.interval.start_hex }}–{{ scenario.interval.end_hex }}（{{ scenario.interval.length }} B）· 会话 {{ sessionCode || "—" }}</p>
          <div class="ovl-leg-buttons">
            <button type="button" class="ovl-btn-a" :disabled="!!busyLeg" @click="runLeg(0)">
              投喂声明甲 · {{ scenario.declarations[0].declaration_id }}（先到）
            </button>
            <button type="button" class="ovl-btn-b" :disabled="!!busyLeg" @click="runLeg(1)">
              投喂声明乙 · {{ scenario.declarations[1].declaration_id }}（同区间重叠）
            </button>
            <button type="button" class="ghost" :disabled="!!busyLeg" @click="runScenario">一键复现 A→B</button>
          </div>
        </div>
        <p v-else class="muted">剧本加载中…</p>
        <p class="error-line" v-if="error">{{ error }}</p>
      </div>

      <div class="ovl-verdicts" v-if="verdicts.length">
        <article v-for="(v, i) in verdicts" :key="i" :class="['ovl-verdict', v.accepted ? 'is-ok' : 'is-bad']">
          <div class="ovl-verdict-head">
            <span :class="v.accepted ? 'ovl-chip ok' : 'ovl-chip bad'">{{ v.accepted ? "认领成功" : (v.decision === 'overlap_rejected' ? "败方已拒绝" : "未受理") }}</span>
            <span class="num">{{ v.declaration ? v.declaration.declaration_id : "—" }}</span>
            <span class="num" v-if="v.claim_id">#{{ v.claim_id }}</span>
          </div>
          <p>{{ v.detail }}</p>
          <p class="muted" v-if="v.winner">赢家：{{ v.winner.declaration_id }}（claim#{{ v.winner.claim_id }} · 正式记录 #{{ v.winner.official_record_id }}）</p>
        </article>
      </div>

      <div class="stats-row ovl-summary" v-if="board">
        <span>声明累计 <b>{{ board.summary.total }}</b></span>
        <span class="ovl-num-ok">认领成功 <b>{{ board.summary.accepted }}</b></span>
        <span class="ovl-num-bad">重叠拒写 <b>{{ board.summary.rejected }}</b></span>
        <span class="ovl-num-warn">无效 <b>{{ board.summary.invalid }}</b></span>
        <span :class="board.summary.double_write_violations ? 'ovl-num-bad' : 'ovl-num-ok'">
          双成违规 <b>{{ board.summary.double_write_violations }}</b>
        </span>
      </div>

      <div class="ovl-stress">
        <button type="button" class="ghost" :disabled="stressBusy" @click="runStress">
          {{ stressBusy ? "并发对打进行中…" : "并发对打压测（16 区间 × 8 路 = 128 投）" }}
        </button>
        <div v-if="stress" :class="['ovl-stress-report', stress.ok ? 'is-ok' : 'is-bad']">
          <p>
            <span :class="stress.ok ? 'ovl-chip ok' : 'ovl-chip bad'">{{ stress.ok ? "压测零双成" : "压测未过" }}</span>
            波次 {{ stress.run_tag }} · 完成 {{ stress.completed }}/{{ stress.total_submissions }} ·
            一区间一胜 {{ stress.intervals_with_exactly_one_winner }}/{{ stress.intervals }} ·
            认领 {{ stress.accepted_total }} · 拒写 {{ stress.rejected_total }} ·
            错误 {{ stress.error_count }} · 耗时 {{ stress.elapsed_ms }} ms · {{ stress.throughput_per_s }} 投/s
          </p>
          <p class="muted" v-if="stress.errors.length">首个错误：{{ stress.errors[0].error }}</p>
          <p class="muted" v-if="stress.bad_intervals.length">异常区间：{{ stress.bad_intervals.join(", ") }}</p>
        </div>
      </div>

      <table class="registry-table ovl-table" v-if="board && board.claims.length">
        <thead><tr><th>声明</th><th>圈定区间</th><th>状态</th><th>判定</th><th>赢家/正式记录</th><th>来源</th><th>时间</th></tr></thead>
        <tbody>
          <tr v-for="c in board.claims" :key="c.id">
            <td class="num">{{ c.declaration_id }}</td>
            <td class="num">{{ c.interval_text }}</td>
            <td><span :class="statusChip(c.status)">{{ c.status === 'accepted' ? '正式认领' : c.status === 'rejected' ? '已拒绝' : '无效' }}</span></td>
            <td>{{ decisionText(c.decision) }}</td>
            <td class="num">
              <template v-if="c.status === 'accepted'">#{{ c.official_record_id }} · {{ c.record_id }}</template>
              <template v-else-if="c.winner_declaration_id">→ {{ c.winner_declaration_id }} (#{{ c.winner_claim_id }})</template>
              <span v-else class="muted">—</span>
            </td>
            <td>{{ c.source }}</td>
            <td>{{ shortTime(c.created_at) }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="muted">本会话尚无区间声明记录；点击上方「一键复现 A→B」开始 SMP-OVERLAP-07。</p>
    </section>
  `,
};
