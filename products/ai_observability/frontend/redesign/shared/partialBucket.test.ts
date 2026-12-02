import { partialFromIndex, partialStroke } from './partialBucket'

describe('partialFromIndex', () => {
    it.each([
        { length: 7, partial: true, expected: 6 },
        { length: 7, partial: false, expected: undefined },
        { length: 2, partial: true, expected: 1 },
        { length: 1, partial: true, expected: undefined },
        { length: 0, partial: true, expected: undefined },
    ])('is $expected for $length buckets when partial is $partial', ({ length, partial, expected }) => {
        expect(partialFromIndex(length, partial)).toBe(expected)
    })
})

describe('partialStroke', () => {
    it.each([
        { length: 7, partial: true, expected: { fromIndex: 6 } },
        { length: 7, partial: false, expected: undefined },
        { length: 1, partial: true, expected: undefined },
    ])('is $expected for $length buckets when partial is $partial', ({ length, partial, expected }) => {
        expect(partialStroke(length, partial)).toEqual(expected)
    })
})
