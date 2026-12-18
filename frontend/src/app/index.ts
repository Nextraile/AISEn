/** Public surface of the network layer in `src/app`. */

export { apiClient, createApiClient, buildUrl, combineSignals } from "@/app/client";
export type { ApiClient } from "@/app/client";

export {
  ApiError,
  DEFAULT_USER_MESSAGES,
  describeError,
  getErrorMessage,
  isApiError,
  isNamedError,
  toApiError,
} from "@/app/errors";
export type { ApiErrorInit, ApiErrorKind } from "@/app/errors";

export {
  createIdleState,
  createLoadingState,
  requestReducer,
} from "@/app/state";
export type {
  ErrorState,
  IdleState,
  LoadingState,
  RequestAction,
  RequestState,
  SuccessState,
} from "@/app/state";

export {
  createLoggingInterceptor,
  isApiEnvelope,
  jsonHeadersInterceptor,
  unwrapEnvelopeInterceptor,
} from "@/app/interceptors";
export type { ApiEnvelope, NetworkLogger } from "@/app/interceptors";

export type {
  ApiClientConfig,
  HttpMethod,
  QueryParams,
  RequestContext,
  RequestOptions,
  RequestInterceptor,
  ResponseContext,
  ResponseInterceptor,
} from "@/app/types";
