/**
 * Discriminated union untuk mengontrol state async (request).
 *
 * Transisi state:
 *
 *   idle ──start──▶ loading ──succeed──▶ success(data)
 *     ▲                │                    │
 *     │                └──fail──▶ error ─────┘ (refetch → start)
 *     └────────────── reset ──────────────────┘
 *
 * Karena state adalah discriminated union, pemakaian `switch (state.status)`
 * di UI dijamin exhaustiveness oleh TypeScript — menambah varian baru akan
 * langsung error di semua konsumen yang belum ditangani.
 */

import type { ApiError } from "@/app/errors";

export interface IdleState {
  readonly status: "idle";
}

export interface LoadingState {
  readonly status: "loading";
}

export interface SuccessState<T> {
  readonly status: "success";
  readonly data: T;
}

export interface ErrorState {
  readonly status: "error";
  readonly error: ApiError;
}

export type RequestState<T> =
  | IdleState
  | LoadingState
  | SuccessState<T>
  | ErrorState;

/** Aksi yang memicu transisi state — juga discriminated union. */
export type RequestAction<T> =
  | { readonly type: "start" }
  | { readonly type: "succeed"; readonly data: T }
  | { readonly type: "fail"; readonly error: ApiError }
  | { readonly type: "reset" };

export function createIdleState<T>(): RequestState<T> {
  return { status: "idle" };
}

export function createLoadingState<T>(): RequestState<T> {
  return { status: "loading" };
}

/**
 * Reducer tunggal untuk seluruh transisi state request.
 * `start` saat sudah loading tidak menghasilkan objek baru (hindari re-render sia-sia).
 */
export function requestReducer<T>(
  state: RequestState<T>,
  action: RequestAction<T>
): RequestState<T> {
  switch (action.type) {
    case "start":
      return state.status === "loading" ? state : { status: "loading" };
    case "succeed":
      return { status: "success", data: action.data };
    case "fail":
      return { status: "error", error: action.error };
    case "reset":
      return state.status === "idle" ? state : { status: "idle" };
    default: {
      const exhaustiveCheck: never = action;
      return exhaustiveCheck;
    }
  }
}

