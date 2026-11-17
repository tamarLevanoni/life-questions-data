import OpenAI from 'openai';
import { z } from 'zod';
import contract from './index-contract.json';

const { embeddingDimensions: EMBEDDING_DIMENSIONS, embeddingModel: EMBEDDING_MODEL } = contract;

let client: OpenAI | undefined;

/** יוצר לקוח OpenAI משותף בעת השימוש הראשון ומכבה ניסיונות חוזרים אוטומטיים. */
function getOpenAI(): OpenAI {
  const apiKey = process.env.OPENAI_API_KEY;
  if (!apiKey) throw new Error('OPENAI_API_KEY is not configured');
  client ??= new OpenAI({ apiKey, maxRetries: 0, timeout: 10_000 });
  return client;
}

const embeddingSchema = z.array(z.number()).length(EMBEDDING_DIMENSIONS).refine(
  (vector) => vector.every((value) => Number.isFinite(Math.fround(value))) && vector.some((value) => Math.fround(value) !== 0),
);
/** ממיר שאילתות או מסמכים לווקטורים באותו מודל ובודק שמספר הווקטורים והממדים מתאימים. */
export async function embedSearchInputs(
  inputs: readonly string[],
  signal = AbortSignal.timeout(15_000),
): Promise<{ vectors: number[][]; inputTokens: number }> {
  if (inputs.length === 0) return { vectors: [], inputTokens: 0 };
  if (inputs.some((input) => !input.trim())) throw new Error('Empty search embedding input');

  const response = await getOpenAI().embeddings.create({
    model: EMBEDDING_MODEL,
    dimensions: EMBEDDING_DIMENSIONS,
    encoding_format: 'float',
    input: [...inputs],
  }, { signal });
  const ordered = [...response.data].sort((a, b) => a.index - b.index);
  if (ordered.length !== inputs.length ||
      ordered.some(({ index, embedding }, position) => index !== position || !embeddingSchema.safeParse(embedding).success)) {
    throw new Error('Invalid OpenAI embedding response');
  }
  return { vectors: ordered.map(({ embedding }) => embedding), inputTokens: response.usage.prompt_tokens };
}
