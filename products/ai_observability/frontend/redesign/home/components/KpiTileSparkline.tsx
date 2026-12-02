import { useMemo } from 'react'

import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'

import { partialFromIndex } from '../../shared/partialBucket'

export interface KpiTileSparklineProps {
    series: (number | null)[]
    lastBucketPartial: boolean
}

export function KpiTileSparkline({ series, lastBucketPartial }: KpiTileSparklineProps): JSX.Element {
    const theme = useChartTheme()
    const data = useMemo(() => series.map((value) => value ?? NaN), [series])
    return (
        <Sparkline
            data={data}
            theme={theme}
            height={32}
            dashedFromIndex={partialFromIndex(series.length, lastBucketPartial)}
        />
    )
}
