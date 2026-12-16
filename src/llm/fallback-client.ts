import type { Env } from "../env";
import type { RepoLlmOverride } from "../config/repos";
import {
  CompletionLengthError,
  LLMClient,
  type ChatCompletionResult,
  type ChatMessage,
  type RequestControl,
  type ToolChatOptions,
  type ToolDefinition,
} from "../robin/llm-client";
import type { UsageContext } from "../robin/usage-report";
import { errorMessage, isCancellationError, isContextLengthError } from "../robin/llm-retry";
import * as core from "../robin/logger";

export type ProviderSlotName = "opencode-go" | "openrouter" | "openrouter-free";

export interface ProviderEndpointConfig {
  slot: ProviderSlotName;
  label: string;
  baseUrl: string;
  apiKey: string;
  model: string;
  reasoningEffort?: string;
  maxOutputTokens?: number;
}

export interface FailoverEvent {
  fromSlot: ProviderSlotName;
  fromModel: string;
  toSlot: ProviderSlotName;
  toModel: string;
  reason: string;
  httpStatus?: number;
}

export interface ActiveProviderState {
  slot: ProviderSlotName;
  label: string;
  model: string;
  failovers: FailoverEvent[];
}

/**
 * The free OpenRouter fallback is an unpinned router (`openrouter/free`): every request can be served by a
 * different, arbitrary model. Reviews and verification done on it are advisory and must not block a merge.
 */
export function isAdvisoryProvider(state: Pick<ActiveProviderState, "slot" | "model">): boolean {
  return state.slot === "openrouter-free" || state.model === "openrouter/free";
}

/** The subset of `LLMClient` the failover chain needs, plus the optional effort downgrade hook. */
export type ResilientLlmClient = Pick<LLMClient, "chatCompletion" | "chatWithTools"> & {
  downgradeReasoningEffort?: () => string | undefined;
};

export type LlmClientFactory = (cfg: ProviderEndpointConfig) => ResilientLlmClient;

/**
 * Resolves the OpenRouter base URL, automatically routing through Cloudflare AI Gateway
 * when both `CF_ACCOUNT_ID` and `CF_AI_GATEWAY_ID` are configured.
 */
export function resolveOpenRouterBaseUrl(env: Env): string {
  const accountId = env.CF_ACCOUNT_ID?.trim();
  const gatewayId = env.CF_AI_GATEWAY_ID?.trim();
  if (accountId && gatewayId) {
    return `https://gateway.ai.cloudflare.com/v1/${encodeURIComponent(accountId)}/${encodeURIComponent(gatewayId)}/openrouter/v1`;
  }
  return (env.OPENROUTER_BASE_URL || "https://openrouter.ai/api/v1").trim();
}

/**
 * Builds the ordered failover chain:
 *   1. OpenCode Go (`deepseek-v4.1-flash` = DeepSeek V4.1 Flash 1017, `reasoning_effort: "high"`)
 *   2. OpenRouter paid/exact fallback (`deepseek/deepseek-v4.1-flash-1017`, `reasoning: { effort: "high", exclude: true }`)
 *   3. Optional OpenRouter free fallback (`openrouter/free`, if distinct from slot 2)
 */
export function buildProviderChain(env: Env, override?: RepoLlmOverride): ProviderEndpointConfig[] {
  const chain: ProviderEndpointConfig[] = [];

  const openCodeKey = env.OPENCODE_GO_API_KEY?.trim();
  if (openCodeKey) {
    chain.push({
      slot: "opencode-go",
      label: "OpenCode Go",
      baseUrl: (env.OPENCODE_GO_BASE_URL || "https://opencode.ai/inference/go/openai/v1").trim(),
      apiKey: openCodeKey,
      model: (override?.primaryModel || env.OPENCODE_GO_MODEL || "deepseek-v4.1-flash").trim(),
      reasoningEffort: (override?.primaryReasoningEffort || env.OPENCODE_GO_REASONING_EFFORT || "high").trim(),
      // The endpoint defaults to 4096-8192 output tokens, which high reasoning can consume
      // before emitting the final JSON review. Pin the larger default here; a completion that
      // still truncates on reasoning is retried at "low" effort before failing over.
      maxOutputTokens: 8_192,
    });
  }

  const openRouterKey = env.OPENROUTER_API_KEY?.trim();
  if (openRouterKey) {
    const orBaseUrl = resolveOpenRouterBaseUrl(env);
    const orModel = (override?.fallbackModel || env.OPENROUTER_MODEL || "deepseek/deepseek-v4.1-flash-1017").trim();
    // Use "low" reasoning when constrained to a 4096-token credit cap on OpenRouter fallback
    // so reasoning tokens don't consume 100% of the output budget.
    const orEffort = (override?.fallbackReasoningEffort || "low").trim();

    chain.push({
      slot: "openrouter",
      label: "OpenRouter",
      baseUrl: orBaseUrl,
      apiKey: openRouterKey,
      model: orModel,
      reasoningEffort: orEffort,
      // Explicit cap prevents OpenRouter from pre-reserving 131k output tokens and returning HTTP 402
      maxOutputTokens: 4_096,
    });

    const freeModel = (override?.freeFallbackModel ?? env.OPENROUTER_FREE_FALLBACK_MODEL ?? "").trim();
    if (freeModel && freeModel !== orModel) {
      chain.push({
        slot: "openrouter-free",
        label: "OpenRouter Free Fallback",
        baseUrl: orBaseUrl,
        apiKey: openRouterKey,
        model: freeModel,
        reasoningEffort: orEffort,
        maxOutputTokens: 4_096,
      });
    }
  }

  if (chain.length === 0) {
    throw new Error(
      "No LLM API keys configured. Set OPENCODE_GO_API_KEY and/or OPENROUTER_API_KEY via `wrangler secret put`.",
    );
  }

  return chain;
}

/**
 * Determines whether an error from the active provider should trigger failover to the next
 * provider in the chain. Context-length and caller-cancellation errors are NOT failed over
 * (context-length drives Robin's own compaction loop; cancellation aborts the run).
 */
export function shouldFailoverError(error: unknown): boolean {
  if (isCancellationError(error)) return false;
  if (isContextLengthError(error)) return false;
  return true;
}

function extractHttpStatus(error: unknown): number | undefined {
  const status = Number((error as { status?: unknown })?.status);
  return Number.isFinite(status) && status > 0 ? status : undefined;
}

const defaultClientFactory: LlmClientFactory = (cfg) =>
  new LLMClient(
    cfg.baseUrl,
    cfg.apiKey,
    cfg.model,
    cfg.maxOutputTokens,
    150_000, // 2.5-minute per-call timeout
    2, // keep retries tight before failing over to next provider
    0.1,
    undefined,
    cfg.reasoningEffort,
  );

/**
 * Resilient LLM client wrapping Robin's `LLMClient` with sticky provider failover
 * (OpenCode Go -> OpenRouter -> OpenRouter Free). Once a primary fails with an
 * unrecoverable error (401/402/403/429/5xx/timeout/quota), the run switches to the
 * next provider and stays on it for the rest of the review to preserve cache/coherence.
 */
export class FallbackLlmClient implements Pick<LLMClient, "chatCompletion" | "chatWithTools"> {
  private activeIndex = 0;
  private readonly clients: ResilientLlmClient[];
  readonly failovers: FailoverEvent[] = [];

  constructor(
    private readonly chain: ProviderEndpointConfig[],
    factory: LlmClientFactory = defaultClientFactory,
  ) {
    if (chain.length === 0) {
      throw new Error("FallbackLlmClient requires at least one provider endpoint.");
    }
    this.clients = chain.map((cfg) => factory(cfg));
  }

  get activeState(): ActiveProviderState {
    const cfg = this.chain[this.activeIndex];
    return {
      slot: cfg.slot,
      label: cfg.label,
      model: cfg.model,
      failovers: [...this.failovers],
    };
  }

  private async runWithFailover<T>(op: (client: ResilientLlmClient) => Promise<T>): Promise<T> {
    let lastError: unknown;
    for (let idx = this.activeIndex; idx < this.clients.length; idx++) {
      this.activeIndex = idx;
      for (;;) {
        try {
          return await op(this.clients[idx]);
        } catch (err) {
          lastError = err;
          // Reasoning can fill the whole output budget and leave no room for the answer. Retry
          // the same provider at a lower effort before spending the next provider in the chain;
          // this is the common failure for high-effort DeepSeek reviews. A streaming router can
          // omit usage even when it truncates, so every length error gets the same bounded
          // downgrade attempt (the client returns undefined once it reaches its lowest effort).
          if (err instanceof CompletionLengthError) {
            const nextEffort = this.clients[idx].downgradeReasoningEffort?.();
            if (nextEffort) {
              core.warning(
                `LLM output truncated on ${this.chain[idx].label} (${this.chain[idx].model}); ` +
                  `retrying at reasoning effort=${nextEffort}.`,
              );
              continue;
            }
          }

          const nextIdx = idx + 1;
          if (nextIdx >= this.clients.length || !shouldFailoverError(err)) {
            throw err;
          }
          const from = this.chain[idx];
          const to = this.chain[nextIdx];
          const reason = errorMessage(err).slice(0, 240);
          const httpStatus = extractHttpStatus(err);
          this.failovers.push({
            fromSlot: from.slot,
            fromModel: from.model,
            toSlot: to.slot,
            toModel: to.model,
            reason,
            httpStatus,
          });
          core.warning(
            `LLM failover: ${from.label} (${from.model}) failed (${reason}) -> switching to ${to.label} (${to.model})`,
          );
          break;
        }
      }
    }
    throw lastError;
  }

  async chatCompletion(
    systemPrompt: string,
    userMessage: string,
    jsonResponseMode = false,
    usageContext?: UsageContext,
    control?: RequestControl,
  ): Promise<ChatCompletionResult> {
    return await this.runWithFailover((client) =>
      client.chatCompletion(systemPrompt, userMessage, jsonResponseMode, usageContext, control),
    );
  }

  async chatWithTools(
    messages: ChatMessage[],
    tools: ToolDefinition[],
    options: ToolChatOptions = {},
  ): Promise<ChatCompletionResult> {
    return await this.runWithFailover((client) => client.chatWithTools(messages, tools, options));
  }
}
