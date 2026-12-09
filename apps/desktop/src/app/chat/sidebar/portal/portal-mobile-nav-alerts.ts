import { useStore } from '@nanostores/react'

import { routineNeedsAttention } from '@/app/routines/routine-model'
import { useRoutinesCopy } from '@/app/routines/routines-copy'
import { $cronJobs } from '@/store/cron'

/** Same attention count the rail paints on Routines, without reaching into the rail module. */
export function useRoutinesAlert(): string | undefined {
  const jobs = useStore($cronJobs)
  const copy = useRoutinesCopy()
  const count = jobs.filter(job => routineNeedsAttention(job)).length

  return count ? copy.railAttention(count) : undefined
}
