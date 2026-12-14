import { useEffect, useRef } from 'react'
import type { ActivityCalendar, ActivityDay } from '@/features/applications/model'
import { cn } from '@/shared/lib/cn'

const LEVEL_CLASS: Record<ActivityDay['level'], string> = {
  0: 'bg-surface-elevated',
  1: 'bg-tier-strong/25',
  2: 'bg-tier-strong/50',
  3: 'bg-tier-strong/75',
  4: 'bg-tier-strong',
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
/** Monday-first, one label in two, as GitHub does. */
const WEEKDAYS = ['Mon', '', 'Wed', '', 'Fri', '', '']

function plural(count: number): string {
  return `${String(count)} application${count === 1 ? '' : 's'}`
}

function dayLabel(date: string): string {
  return new Date(`${date}T00:00:00Z`).toLocaleDateString('en-GB', {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    timeZone: 'UTC',
  })
}

/** The month a column opens, shown only on the first column of each month. */
function monthLabels(weeks: ActivityCalendar['weeks']): string[] {
  let previous = -1
  return weeks.map((week) => {
    const first = week.find((cell) => cell !== null)
    const month = first ? Number(first.date.slice(5, 7)) - 1 : previous
    if (month === previous) return ''
    previous = month
    return MONTHS[month] ?? ''
  })
}

/**
 * Applications per day, the way GitHub draws contributions (one column per week, darker green
 * for busier days). Scrolls sideways on a phone, opened on the latest weeks.
 */
export function ActivityHeatmap({ calendar, caption }: { calendar: ActivityCalendar; caption: string }) {
  const scroller = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const element = scroller.current
    if (element) element.scrollLeft = element.scrollWidth
  }, [calendar])
  const months = monthLabels(calendar.weeks)

  return (
    <section aria-label="Applications per day" className="mb-4 w-fit max-w-full rounded-md border border-border px-3 py-2">
      <div className="mb-2 flex flex-wrap items-baseline gap-x-3 text-xs">
        <h2 className="font-semibold uppercase tracking-wide text-text-secondary">
          {plural(calendar.total)} {caption}
        </h2>
        {calendar.max > 0 && <span className="text-text-tertiary">busiest day: {calendar.max}</span>}
      </div>
      <div ref={scroller} className="overflow-x-auto pb-1">
        <div
          role="img"
          aria-label={`${plural(calendar.total)} between ${dayLabel(calendar.start)} and ${dayLabel(calendar.end)}`}
          className="inline-grid grid-flow-col gap-[3px] text-[10px] leading-none text-text-tertiary"
          style={{ gridTemplateRows: 'auto repeat(7, 11px)', gridTemplateColumns: `auto repeat(${String(calendar.weeks.length)}, 11px)` }}
        >
          <span />
          {WEEKDAYS.map((label, index) => (
            <span key={index} className="pr-1 leading-[11px]">
              {label}
            </span>
          ))}
          {calendar.weeks.map((week, column) => [
            <span key={`m${String(column)}`} className="h-3 overflow-visible whitespace-nowrap">
              {months[column]}
            </span>,
            ...week.map((cell, row) =>
              cell === null ? (
                <span key={`${String(column)}-${String(row)}`} />
              ) : (
                <span
                  key={cell.date}
                  data-testid="activity-day"
                  data-count={cell.count}
                  title={`${cell.count === 0 ? 'No applications' : plural(cell.count)} on ${dayLabel(cell.date)}`}
                  className={cn('size-[11px] rounded-[2px]', LEVEL_CLASS[cell.level])}
                />
              ),
            ),
          ])}
        </div>
      </div>
      <div aria-hidden className="mt-1 flex items-center justify-end gap-[3px] text-[10px] text-text-tertiary">
        <span className="mr-1">Less</span>
        {([0, 1, 2, 3, 4] as const).map((level) => (
          <span key={level} className={cn('size-[11px] rounded-[2px]', LEVEL_CLASS[level])} />
        ))}
        <span className="ml-1">More</span>
      </div>
    </section>
  )
}
