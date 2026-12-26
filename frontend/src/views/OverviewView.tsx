import { api } from "../lib/api";
import { useApi } from "../hooks/useApi";
import { usePolling } from "../hooks/usePolling";
import {
  fmtCost,
  fmtNum,
  getCurrencyCode,
  pluginHitRate,
  pluginLabel,
  shortModelName,
  shortUmo,
  windowLabel,
  windowToDays,
} from "../lib/format";
import type { AlertTab, Window } from "../lib/types";
import type { ChartColors } from "../hooks/useChartColors";
import { StatCardGrid } from "../components/StatCardGrid";
import { DeltaBadge } from "../components/DeltaBadge";
import { Panel } from "../components/Panel";
import { ProgressBar } from "../components/ProgressBar";
import { Loading, ErrorBox, Empty } from "../components/Feedback";
import { AlertsBar } from "../components/AlertsBar";
import { AiDiag } from "../components/AiDiag";
import { LineTrend } from "../components/charts/LineTrend";
import { CostTrend } from "../components/charts/CostTrend";
import { ModelCostBar } from "../components/charts/ModelCostBar";
import { TokenStack } from "../components/charts/TokenStack";
import { TopSessionsBar } from "../components/charts/TopSessionsBar";

export function OverviewView({
  window: win,
  refreshNonce,
  colors,
  onNavigate,
}: {
  window: Window;
  refreshNonce: number;
  colors: ChartColors;
  onNavigate?: (tab: AlertTab) => void;
}) {
  const days = windowToDays(win);
  const overview = useApi(() => api.getOverview(win), [win, refreshNonce]);
  const timeline = useApi(() => api.getTimeline(windowToDays(win), "day"), [
    win,
    refreshNonce,
  ]);
  const compare = useApi(() => api.getCompare(win), [win, refreshNonce]);
  const alerts = useApi(() => api.getAlerts(win), [win, refreshNonce]);
  // Token 构成固定展示 1天/7天/30天，不随顶部粒度切换变化
  const ov1d = useApi(() => api.getOverview("daily"), [refreshNonce]);
  const ov7d = useApi(() => api.getOverview("weekly"), [refreshNonce]);
  const ov30d = useApi(() => api.getOverview("monthly"), [refreshNonce]);

  // 仅总览轮询：30s 刷新四路数据；组件卸载自动停。
  usePolling(
    () => {
      overview.refetch();
      timeline.refetch();
      compare.refetch();
      alerts.refetch();
    },
    30000,
    true,
  );

  if (overview.loading && !overview.data) return <Loading />;
  if (overview.error) return <ErrorBox message={`加载总览失败：${overview.error}`} />;

  const r = overview.data;
  const u = (r?.usage || {}) as {
    count?: number;
    token_input_other?: number;
    token_input_cached?: number;
    token_output?: number;
  };
  const wl = windowLabel(win);

  const cards = [
    {
      label: "成本",
      value: fmtCost(r?.cost),
      sub: `${getCurrencyCode()} · ${wl}`,
      delta: <DeltaBadge cmp={compare.data ?? null} field="cost" />,
    },
    {
      label: "调用次数",
      value: fmtNum(u.count),
      sub: wl,
      delta: <DeltaBadge cmp={compare.data ?? null} field="count" />,
    },
    {
      label: "平均缓存命中率",
      value: `${r?.cache_hit_rate || 0}%`,
      sub: `${r?.cache_samples || 0} 样本`,
    },
    {
      label: "平均上下文注入",
      value: fmtNum(r?.avg_injection),
      sub: `${r?.injection_samples || 0} 样本 · token`,
    },
  ];

  const byModel = (r?.cost_by_model || [])
    .slice(0, 8)
    .map((m) => ({ model: shortModelName(m.model), cost: m.cost }));
  // Token 构成：固定三组
  const tokenStackData = [
    {
      label: "1天",
      other: (ov1d.data?.usage?.token_input_other || 0),
      cached: (ov1d.data?.usage?.token_input_cached || 0),
      output: (ov1d.data?.usage?.token_output || 0),
    },
    {
      label: "7天",
      other: (ov7d.data?.usage?.token_input_other || 0),
      cached: (ov7d.data?.usage?.token_input_cached || 0),
      output: (ov7d.data?.usage?.token_output || 0),
    },
    {
      label: "30天",
      other: (ov30d.data?.usage?.token_input_other || 0),
      cached: (ov30d.data?.usage?.token_input_cached || 0),
      output: (ov30d.data?.usage?.token_output || 0),
    },
  ];
  const hasTokens = tokenStackData.some(
    (d) => d.other + d.cached + d.output > 0,
  );
  const top = (r?.top_sessions || [])
    .slice(0, 8)
    .reverse()
    .map((s) => ({ umo: shortUmo(s.umo), tokens: s.tokens, cost: s.cost || 0 }));
  const byCost = (r?.top_sessions_by_cost || [])
    .slice(0, 8)
    .map((s) => ({ model: shortUmo(s.umo), cost: s.cost || 0 }));
  const byPlugin = r?.cost_by_plugin || [];
  const series = timeline.data?.series ?? [];
  const costSeries = timeline.data?.cost_series ?? [];
  const alertItems = alerts.data || [];

  return (
    <div>
      {alertItems.length > 0 && onNavigate && (
        <AlertsBar alerts={alertItems} onNavigate={onNavigate} />
      )}
      <StatCardGrid items={cards} />
      <AiDiag />
      <div className="grid-2">
        <Panel title={`用量趋势（近 ${days} 天）`}>
          {series.length ? (
            <div className="chart-box">
              <LineTrend series={series} colors={colors} />
            </div>
          ) : (
            <Empty text="暂无时序数据" />
          )}
        </Panel>
        <Panel title={`成本趋势（近 ${days} 天）`}>
          {costSeries.length ? (
            <div className="chart-box">
              <CostTrend data={costSeries} colors={colors} />
            </div>
          ) : (
            <Empty text="暂无成本时序数据" />
          )}
        </Panel>
      </div>
      <div className="grid-2">
        <Panel title="按模型成本">
          {byModel.length ? (
            <div className="chart-box">
              <ModelCostBar data={byModel} colors={colors} />
            </div>
          ) : (
            <Empty text="暂无模型成本数据" />
          )}
        </Panel>
        <Panel title="Top 会话（按成本）">
          {byCost.length ? (
            <div className="chart-box">
              <ModelCostBar data={byCost} colors={colors} />
            </div>
          ) : (
            <Empty text="暂无会话数据" />
          )}
        </Panel>
      </div>
      <div className="grid-2">
        <Panel title="Top 会话（按 token）">
          {top.length ? (
            <div className="chart-box">
              <TopSessionsBar data={top} colors={colors} />
            </div>
          ) : (
            <Empty text="暂无会话数据" />
          )}
        </Panel>
        <Panel title="Token 构成">
          {hasTokens ? (
            <div className="chart-box">
              <TokenStack
                data={tokenStackData}
                colors={colors}
              />
            </div>
          ) : (
            <Empty text="暂无 token 数据" />
          )}
        </Panel>
      </div>
      {byPlugin.some((p) => p.key !== "<legacy>" && p.key !== "<core>") && (
        <Panel title="插件成本与缓存命中率">
          <div style={{ overflowX: "auto" }}>
            <table>
              <thead>
                <tr>
                  <th>插件</th>
                  <th>调用</th>
                  <th>非缓存输入</th>
                  <th>缓存输入</th>
                  <th>输出</th>
                  <th>缓存命中率</th>
                  <th>成本</th>
                  <th>费用占比</th>
                </tr>
              </thead>
              <tbody>
                {byPlugin.slice(0, 10).map((p) => (
                  <tr key={p.key}>
                    <td className="mono" title={p.key}>
                      {pluginLabel(p.key)}
                    </td>
                    <td>{fmtNum(p.count)}</td>
                    <td>{fmtNum(p.token_input_other)}</td>
                    <td>{fmtNum(p.token_input_cached)}</td>
                    <td>{fmtNum(p.token_output)}</td>
                    <td>{pluginHitRate(p.cache_hit_rate)}</td>
                    <td>{fmtCost(p.cost)}</td>
                    <td style={{ minWidth: 120 }}>
                      <ProgressBar ratio={p.cost_pct} warnAt={25} badAt={50}>
                        {p.cost_pct}%
                      </ProgressBar>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {byPlugin.length > 10 && (
            <p className="muted small">仅显示成本前 10 项，可在「明细」中按插件查看全部记录。</p>
          )}
        </Panel>
      )}
    </div>
  );
}
