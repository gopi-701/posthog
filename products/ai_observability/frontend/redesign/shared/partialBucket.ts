/** The index a chart dashes from when its last bucket is still filling: the point of that bucket, so only the segment into it is dashed. */
export function partialFromIndex(length: number, lastBucketPartial: boolean): number | undefined {
    return lastBucketPartial && length >= 2 ? length - 1 : undefined
}

export function partialStroke(length: number, lastBucketPartial: boolean): { fromIndex: number } | undefined {
    const fromIndex = partialFromIndex(length, lastBucketPartial)
    return fromIndex === undefined ? undefined : { fromIndex }
}
