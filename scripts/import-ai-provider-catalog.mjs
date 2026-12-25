// Usage: node scripts/import-ai-provider-catalog.mjs <extracted @oh-my-pi/pi-catalog package>
import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const packageDir = resolve(process.argv[2]);
const read = (path) => readFileSync(resolve(packageDir, path), 'utf8');
const { openModelCatalog, getCatalogProviders, getCatalogProvider } = await import(
  pathToFileURL(resolve(packageDir, 'src/model-catalog-format.ts')).href
);
const catalog = openModelCatalog(JSON.parse(read('src/models.json')));
const rules = JSON.parse(read('src/compat/rules.json'));
const policies = new Map(rules.auth.providers.map((policy) => [policy.id, policy]));
const groups = {
  '国际': 'openai anthropic google xai mistral groq cerebras fireworks together deepinfra meta sakana inception gmi-cloud baseten sambanova venice',
  '国内': 'deepseek moonshot minimax minimax-cn minimax-code minimax-code-cn zai zhipu-coding-plan alibaba-coding-plan alibaba-token-plan qianfan stepfun xiaomi xiaomi-token-plan-ams xiaomi-token-plan-cn xiaomi-token-plan-sgp kimi-code siliconflow umans',
  '聚合与网关': 'openrouter vercel-ai-gateway kilo nanogpt zenmux opencode-zen opencode-go huggingface aimlapi cloudflare-ai-gateway commandcode synthetic nvidia novita wafer-serverless coreweave yolo-auto cline-pass',
};
const regions = {
  moonshot: { '国际': 'https://api.moonshot.ai/v1', '中国': 'https://api.moonshot.cn/v1' },
  minimax: { '国际': 'https://api.minimax.io/anthropic', '中国': 'https://api.minimaxi.com/anthropic' },
};
const unsupported = new Set(['cursor', 'amazon-bedrock', 'azure', 'google-vertex', 'openai-codex', 'google-gemini-cli', 'google-antigravity']);
const protocols = {
  'openai-completions': 'chat_completions', 'openai-responses': 'responses',
  'anthropic-messages': 'anthropic_messages', 'google-generative-ai': 'gemini_generate_content', openrouter: 'responses',
};
const rows = [];
for (const id of getCatalogProviders(catalog)) {
  const entries = Object.values(getCatalogProvider(catalog, id));
  if (!entries.some((model) => protocols[model.api]) && !unsupported.has(id)) continue;
  const rule = rules.providers[id];
  const auth = policies.get(id);
  const keyless = rule?.allowUnauthenticated === true;
  const login = ['request', 'hook'].includes(auth?.refresh?.kind) || (auth?.login && !rule?.envVars?.length);
  const routes = new Map();
  const models = {};
  const non_chat = [];
  for (const model of entries) {
    if (model.id.length > 100) continue;
    const protocol = protocols[model.api];
    if ((model.kind ?? 'chat') !== 'chat') {
      non_chat.push(model.id);
      continue;
    }
    if (!protocol) continue;
    const base = model.baseUrl?.replace(/\/+$/, '') || '';
    if (/^https?:\/\//.test(base) && !/[{}<>?#]/.test(base)) {
      const counts = routes.get(protocol) || new Map();
      counts.set(base, (counts.get(base) || 0) + 1);
      routes.set(protocol, counts);
    }
    const priceKnown = Object.values(model.cost || {}).some((cost) => cost > 0);
    models[model.id] = {
      label: model.name, series: model.identity?.family, context: model.contextWindow || null,
      max_output: model.maxTokens || null, vision: model.input.includes('image'),
      supports_reasoning: model.reasoning, tools: model.supportsTools, protocol,
      ...(priceKnown ? {price_input: String(model.cost.input), price_output: String(model.cost.output)} : {}),
    };
  }
  const addresses = Object.fromEntries([...routes].map(([protocol, counts]) => [protocol,
    [...counts].sort((a, b) => b[1] - a[1])[0][0],
  ]));
  const protocol = Object.keys(addresses)[0] || 'chat_completions';
  const reason = keyless ? '' : login ? '需要登录' : !rule?.envVars?.length ? '暂不支持此认证方式' : '';
  rows.push({id, name: auth?.name || id, group: Object.keys(groups).find((name) => groups[name].split(' ').includes(id)) || '其他',
    protocol, addresses, regions: regions[id] || {}, keyless, reason: reason || (addresses[protocol] ? '' : '需要填写实例地址'), models, non_chat});
}

const target = new URL('../app/services/ai_provider_catalog.json', import.meta.url);
writeFileSync(target, '[\n' + rows.map((row) => {
  const { models, ...template } = row;
  return JSON.stringify(template).slice(0, -1) + ',"models":{\n' + Object.entries(models)
    .map(([id, metadata]) => JSON.stringify(id) + ':' + JSON.stringify(metadata)).join(',\n') + '\n}}';
}).join(',\n') + '\n]\n');
writeFileSync(new URL('../app/services/ai_provider_catalog.LICENSE', import.meta.url), read('LICENSE'));
