/**
 * ECharts 按需引入入口。
 *
 * 全量 `import 'echarts'` 会把所有图表/组件/坐标系打进 echarts chunk（~1 MB）。
 * 这里只注册本项目实际用到的模块：line/bar/candlestick/scatter 图表 +
 * title/tooltip/legend/grid/dataZoom/markLine 组件 + canvas 渲染器，
 * 其余视图一律 `import echarts from '../utils/echarts'` 使用同一实例。
 */
import * as echarts from 'echarts/core'
import { LineChart, BarChart, CandlestickChart, ScatterChart } from 'echarts/charts'
import {
  TitleComponent,
  TooltipComponent,
  LegendComponent,
  GridComponent,
  DataZoomComponent,
  MarkLineComponent,
  MarkPointComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

// TooltipComponent 内部会一并安装 axisPointer（K线图 tooltip.axisPointer: cross 依赖它）
echarts.use([
  LineChart,
  BarChart,
  CandlestickChart,
  ScatterChart,
  TitleComponent,
  TooltipComponent,
  LegendComponent,
  GridComponent,
  DataZoomComponent,
  MarkLineComponent,
  MarkPointComponent,
  CanvasRenderer,
])

export default echarts
export type { ECharts } from 'echarts/core'
