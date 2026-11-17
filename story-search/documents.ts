import { createHash } from 'node:crypto';

export const STORY_SEARCH_LAYOUT = 'scenario-principle-expansion';
export const SEARCH_RECIPE_VERSION = 3;
export const SEARCH_INDEX_LAYOUTS = ['split', 'combined', STORY_SEARCH_LAYOUT] as const;
export type SearchIndexLayout = (typeof SEARCH_INDEX_LAYOUTS)[number];
export type SearchDocumentKind = 'scenario' | 'principle' | 'expansion' | 'combined';

export const PRINCIPLE_WORD_LIMIT = 240;
const WORD = /[\p{L}\p{N}][\p{L}\p{M}\p{N}]*(?:[׳״'"`־-][\p{L}\p{N}][\p{L}\p{M}\p{N}]*)*/gu;

export interface StorySearchContent {
  title: string;
  storyBody: string;
  legalQuestion: string;
  shortAnswer: string;
  summaryAi: string | null;
  conceptsFromIndex: string[];
  conceptsAi: string[];
  expansion: string | null;
}

export interface SearchDocument {
  kind: SearchDocumentKind;
  part: number;
  content: string;
  contentHash: string;
  embed: boolean;
}

/** סופר מילים באופן שמכיר גם בראשי תיבות ובמילים מחוברות במקף. */
export function countSearchWords(text: string): number {
  return [...text.matchAll(WORD)].length;
}

/** מחבר רק שדות שיש בהם תוכן ושומר כל שדה בשורה משלו. */
function textLines(parts: readonly (string | null)[]): string {
  return parts.map((part) => part?.trim()).filter(Boolean).join('\n');
}

/** חותך בגבול מילה ומשאיר את הפיסוק המקורי בטקסט שנשמר. */
function limitWords(text: string, limit: number): string {
  const next = [...text.matchAll(WORD)][limit];
  return next ? text.slice(0, next.index).trim() : text;
}

/** בונה מסמך אינדקס עם חתימת תוכן שמאפשרת לזהות שינוי ולהשתמש שוב בווקטור קיים. */
function makeDocument(kind: SearchDocumentKind, content: string, embed: boolean): SearchDocument {
  return {
    kind,
    part: 0,
    content,
    embed,
    contentHash: createHash('sha256').update(content).digest('hex'),
  };
}

/** מרכיב טקסט נפרד לתיאור המקרה, לעיקרון שעולה מהשאלה והתשובה ולהרחבה. */
export function storySearchTexts(story: StorySearchContent) {
  const concepts = [...new Set([...story.conceptsFromIndex, ...story.conceptsAi].map((tag) => tag.trim()))];
  return {
    scenario: textLines([story.title, story.storyBody]),
    principle: textLines([story.legalQuestion, story.shortAnswer, story.summaryAi, ...concepts]) || story.title.trim(),
    expansion: story.expansion?.trim() ?? '',
  };
}

/** בונה מסמכים לפי תצורת האינדקס ומסמן לאילו מהם דרושה הטמעה. */
export function buildStorySearchDocuments(story: StorySearchContent, layout: SearchIndexLayout): SearchDocument[] {
  const { scenario, principle: fullPrinciple, expansion } = storySearchTexts(story);
  const coreWords = countSearchWords(textLines([story.legalQuestion, story.shortAnswer]));
  // מגבלת האורך מקצרת את התוכן המשלים תוך שמירה על השאלה והתשובה המלאות.
  const principle = limitWords(fullPrinciple, Math.max(PRINCIPLE_WORD_LIMIT, coreWords));
  const documents: SearchDocument[] = [];

  // גם בתצורה עם וקטור משותף, המסמכים הנפרדים זמינים לחיפוש מילולי.
  const splitVectors = layout !== 'combined';
  if (scenario) documents.push(makeDocument('scenario', scenario, splitVectors));
  if (principle) documents.push(makeDocument('principle', principle, splitVectors));

  if (layout === 'combined') {
    const content = textLines([scenario, principle]);
    if (content) documents.push(makeDocument('combined', content, true));
  }

  if (expansion) documents.push(makeDocument('expansion', expansion, layout === STORY_SEARCH_LAYOUT));
  return documents;
}
