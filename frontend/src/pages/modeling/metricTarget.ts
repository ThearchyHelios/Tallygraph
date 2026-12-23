export function modelingMetricLink(workspace: string, metric: {key: string; version: number}) {
  const params = new URLSearchParams({
    ws: workspace, metric: metric.key, version: String(metric.version), tab: 'maintenance',
  })
  return '/modeling?' + params.toString()
}
