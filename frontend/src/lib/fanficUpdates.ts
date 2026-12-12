/*
 * Queue and follow FanFicFare check/update runs.
 *
 * The worker task is the same one the classic admin page uses, so several runs
 * may wait behind each other; each keeps its own status and results. A check
 * fetches into a cache and never writes the library, so an update can apply
 * what a check already fetched.
 */
import { useMutation, useQuery } from '@tanstack/react-query';

import {
  apiGet, apiPost, TASK_CANCELLED, TASK_ENDED, TASK_FAILED, TASK_FINISHED,
} from './api';

export type FanficMode = 'check' | 'update';
export type FanficStatus = 'updated' | 'unchanged' | 'unsupported' | 'failed';

export interface FanficBookResult {
  book_id: number;
  title: string;
  site: string;
  status: FanficStatus;
  message: string;
  /** `cache` means the update reused a fetched EPUB; `fetched` means it had
   *  to fetch the story again. */
  source?: 'cache' | 'fetched';
  kepub_invalidated?: boolean;
}

export interface FanficRun {
  task_id: string;
  mode: FanficMode;
  /** Worker stat: 0 waiting, 2 started, 1 failed, 3 finished, 4 ended,
   *  5 cancelled (see cps/services/worker.py). */
  status: number;
  progress: number;
  message: string;
  error: string;
  processed: number;
  total: number;
  counts: {
    updated: number;
    unchanged: number;
    unsupported: number;
    failed: number;
    from_cache: number;
  };
  results: FanficBookResult[];
}

const FANFIC_TERMINAL_STATUSES: readonly number[] = [
  TASK_FAILED, TASK_FINISHED, TASK_ENDED, TASK_CANCELLED,
];

/** True once the worker will not change the run's status again. */
export function isFanficRunFinished(status: number | undefined): boolean {
  return status !== undefined && FANFIC_TERMINAL_STATUSES.includes(status);
}

/** Queue a run for all fanfic books (`bookIds` omitted) or a selection. */
export function useFanficRun() {
  return useMutation({
    mutationFn: (v: { mode: FanficMode; bookIds?: number[] }) =>
      apiPost<{ success: boolean; queued: boolean; mode: FanficMode; task_id: string }>(
        '/api/v1/admin/fanfic-updates/run',
        { mode: v.mode, book_ids: v.bookIds },
      ),
  });
}

/** Poll one run until it ends, then stop. */
export function useFanficRunFollow(taskId: string | null) {
  const query = useQuery<{ run: FanficRun }>({
    queryKey: ['fanfic-run', taskId],
    queryFn: () => apiGet<{ run: FanficRun }>(`/api/v1/admin/fanfic-updates/runs/${taskId}`),
    enabled: !!taskId,
    // A 404 means the worker pruned the run; retrying cannot bring it back.
    retry: false,
    refetchInterval: (query) => (
      isFanficRunFinished(query.state.data?.run?.status) ? false : 1500
    ),
  });
  return { run: query.data?.run, error: query.error };
}
