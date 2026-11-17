import { SQL } from 'bun';
import { parseArgs } from 'node:util';
import { fileURLToPath } from 'node:url';
import { embedSearchInputs } from './embeddings';
import contract from './index-contract.json';
import {
  buildStorySearchDocuments,
  countSearchWords,
  SEARCH_INDEX_LAYOUTS,
  SEARCH_RECIPE_VERSION,
  STORY_SEARCH_LAYOUT,
  PRINCIPLE_WORD_LIMIT,
  storySearchTexts,
  type SearchDocument,
  type SearchIndexLayout,
  type StorySearchContent,
} from './documents';

const { indexId: STORY_SEARCH_INDEX_ID, embeddingModel: EMBEDDING_MODEL } = contract;

const STORY_BATCH_SIZE = 50;
const EMBEDDING_BATCH_SIZE = 32;
const USAGE = `Usage:
  bun run story-search/search-index.ts migrate
  bun run story-search/search-index.ts status [--layout <layout>]
  bun run story-search/search-index.ts backfill [--layout <layout>]

The command uses DIRECT_URL or DATABASE_URL to connect to the application catalog.
Model: ${EMBEDDING_MODEL}
Layouts: ${SEARCH_INDEX_LAYOUTS.join(', ')} (default: ${STORY_SEARCH_LAYOUT})`;

interface CatalogStory extends StorySearchContent {
  id: string;
}

interface StoredDocument {
  story_id: string;
  kind: SearchDocument['kind'];
  part: number;
  content_hash: string;
  embedding_model: string | null;
  has_embedding: boolean;
}

interface PendingDocument extends SearchDocument {
  storyId: string;
  vector: string | null;
}

interface WorkItem {
  story: CatalogStory;
  documents: SearchDocument[];
  pending: PendingDocument[];
  obsolete: StoredDocument[];
}

/** מזהה מסמך בתוך מקרה לפי סוג וחלק, לצורך השוואה למסמכים שכבר נשמרו. */
function documentKey(document: { kind: string; part: number }): string {
  return `${document.kind}:${document.part}`;
}

/** משווה את מסמכי המקרה שנבנו כעת לגרסה השמורה ומסמן מה דורש עדכון. */
function getWork(story: CatalogStory, stored: StoredDocument[], layout: SearchIndexLayout): WorkItem {
  const documents = buildStorySearchDocuments(story, layout);
  const byKey = new Map(stored.map((document) => [documentKey(document), document]));
  const expectedKeys = new Set(documents.map(documentKey));
  const pending = documents.filter((document) => {
    const existing = byKey.get(documentKey(document));
    return existing?.content_hash !== document.contentHash
      || existing.has_embedding !== document.embed
      || existing.embedding_model !== (document.embed ? EMBEDDING_MODEL : null);
  });
  return {
    story,
    documents,
    pending: pending.map((document) => ({ ...document, storyId: story.id, vector: null })),
    obsolete: stored.filter((document) => !expectedKeys.has(documentKey(document))),
  };
}

/** מוודא שמאפייני האינדקס תואמים להגדרות הבנייה ויוצר רשומה לפני האינדוקס הראשון. */
async function verifyVersion(sql: SQL, layout: SearchIndexLayout, create: boolean): Promise<boolean> {
  if (create) {
    await sql`
      INSERT INTO story_search_index_versions (index_version, embedding_model, layout, recipe_version)
      VALUES (${STORY_SEARCH_INDEX_ID}, ${EMBEDDING_MODEL}, ${layout}, ${SEARCH_RECIPE_VERSION})
      ON CONFLICT (index_version) DO NOTHING
    `;
  }
  const [record] = await sql<{ embedding_model: string; layout: string; recipe_version: number }[]>`
    SELECT embedding_model, layout, recipe_version FROM story_search_index_versions
    WHERE index_version = ${STORY_SEARCH_INDEX_ID}
  `;
  if (!record) return false;
  if (record.embedding_model !== EMBEDDING_MODEL || record.layout !== layout || record.recipe_version !== SEARCH_RECIPE_VERSION) {
    throw new Error('The configured model, layout, or document recipe differs from the existing search index.');
  }
  return true;
}

/** מחפש וקטורים לשימוש חוזר לפי מודל וחתימת תוכן, ושולח לספק רק את המסמכים שנותרו. */
async function embedPending(sql: SQL, work: WorkItem[]): Promise<number> {
  const pending = work.flatMap((item) => item.pending.filter((document) => document.embed));
  const uniqueInputs = [...new Map(pending.map((document) => [document.contentHash, document])).values()];
  if (!uniqueInputs.length) return 0;
  // Embedding request formatting is model-specific and fixed for these recipes.
  // Bump the recipe and compatibility floor if the provider input format changes.
  const reusable = await sql<{ content_hash: string; vector: string }[]>`
    SELECT DISTINCT ON (d.content_hash) d.content_hash, d.embedding::text AS vector
    FROM story_search_documents d
    JOIN story_search_index_versions v ON d.index_version = v.index_version
    WHERE d.embedding_model = ${EMBEDDING_MODEL}
      AND d.embedding IS NOT NULL
      AND v.recipe_version BETWEEN 1 AND ${SEARCH_RECIPE_VERSION}
      AND d.content_hash IN ${sql(uniqueInputs.map((document) => document.contentHash))}
    ORDER BY d.content_hash, (d.index_version = ${STORY_SEARCH_INDEX_ID}) DESC, d.index_version
  `;
  const vectors = new Map(reusable.map(({ content_hash, vector }) => [content_hash, vector]));
  const missing = uniqueInputs.filter(({ contentHash }) => !vectors.has(contentHash));
  let inputTokens = 0;
  for (let start = 0; start < missing.length; start += EMBEDDING_BATCH_SIZE) {
    const batch = missing.slice(start, start + EMBEDDING_BATCH_SIZE);
    const result = await embedSearchInputs(batch.map((document) => document.content));
    inputTokens += result.inputTokens;
    batch.forEach((document, index) => vectors.set(document.contentHash, JSON.stringify(result.vectors[index])));
  }
  for (const document of pending) {
    const vector = vectors.get(document.contentHash);
    if (!vector) throw new Error('Missing embedding for a search document.');
    document.vector = vector;
  }
  return inputTokens;
}

/** שומר מקבץ מסמכים בעסקה לאחר בדיקה שתוכן המקרה לא השתנה בזמן חישוב הווקטורים. */
async function writeWork(sql: SQL, work: WorkItem[], layout: SearchIndexLayout): Promise<number> {
  const changed = work.filter((item) => item.pending.length || item.obsolete.length);
  if (changed.length === 0) return 0;

  return sql.begin(async (tx) => {
    const currentStories = await tx<CatalogStory[]>`
      SELECT id, title, "storyBody", "legalQuestion", "shortAnswer", "summaryAi",
             "conceptsFromIndex", "conceptsAi", expansion
      FROM stories
      WHERE id IN ${tx(changed.map((item) => item.story.id))}
      ORDER BY id
      FOR UPDATE
    `;
    const byId = new Map(currentStories.map((story) => [story.id, story]));
    const ready = changed.filter((item) => {
      const story = byId.get(item.story.id);
      if (!story) return false;
      const current = buildStorySearchDocuments(story, layout);
      return current.length === item.documents.length && current.every((document, index) => (
        documentKey(document) === documentKey(item.documents[index]) && document.contentHash === item.documents[index].contentHash
      ));
    });

    const pending = ready.flatMap((item) => item.pending);
    if (pending.length) {
      await tx`
        INSERT INTO story_search_documents
          (story_id, index_version, kind, part, content, content_hash, embedding_model, embedding)
        SELECT source."storyId", ${STORY_SEARCH_INDEX_ID}, source.kind, source.part, source.content, source."contentHash",
               CASE WHEN source.embed THEN ${EMBEDDING_MODEL} ELSE NULL END, source.vector::vector
        FROM jsonb_to_recordset(${JSON.stringify(pending)}::text::jsonb) AS source(
          "storyId" TEXT, kind TEXT, part INTEGER, content TEXT, "contentHash" TEXT, embed BOOLEAN, vector TEXT
        )
        ON CONFLICT (story_id, index_version, kind, part) DO UPDATE SET
          content = EXCLUDED.content,
          content_hash = EXCLUDED.content_hash,
          embedding_model = EXCLUDED.embedding_model,
          embedding = EXCLUDED.embedding
        WHERE story_search_documents.content_hash IS DISTINCT FROM EXCLUDED.content_hash
           OR story_search_documents.embedding_model IS DISTINCT FROM EXCLUDED.embedding_model
           OR (story_search_documents.embedding IS NULL) <> (EXCLUDED.embedding IS NULL)
      `;
    }

    const obsolete = ready.flatMap((item) => item.obsolete.map(({ story_id, kind, part }) => ({ story_id, kind, part })));
    if (obsolete.length) {
      await tx`
        DELETE FROM story_search_documents AS document
        USING jsonb_to_recordset(${JSON.stringify(obsolete)}::text::jsonb) AS old(story_id TEXT, kind TEXT, part INTEGER)
        WHERE document.index_version = ${STORY_SEARCH_INDEX_ID}
          AND document.story_id = old.story_id AND document.kind = old.kind AND document.part = old.part
      `;
    }
    return changed.length - ready.length;
  });
}

/** סופר מסמכים חסרים ומודד את אורך המקורות לפני העיבוד. */
function recordCoverage(work: WorkItem[], coverage: {
  incompleteStories: number;
  pendingDocuments: number;
  obsoleteDocuments: number;
  documentsByKind: Record<SearchDocument['kind'], number>;
  overWordLimit: { principle: number };
  maxSourceWords: { scenario: number; principle: number; expansion: number };
}) {
  for (const item of work) {
    if (item.pending.length || item.obsolete.length || item.documents.length === 0) coverage.incompleteStories++;
    coverage.pendingDocuments += item.pending.length;
    coverage.obsoleteDocuments += item.obsolete.length;
    for (const document of item.documents) coverage.documentsByKind[document.kind]++;
    const sources = storySearchTexts(item.story);
    for (const kind of ['scenario', 'principle', 'expansion'] as const) {
      const words = countSearchWords(sources[kind]);
      if (kind === 'principle' && words > PRINCIPLE_WORD_LIMIT) coverage.overWordLimit.principle++;
      coverage.maxSourceWords[kind] = Math.max(coverage.maxSourceWords[kind], words);
    }
  }
}

/** עובר באצוות על הקטלוג. מצב בדיקה אוסף נתוני כיסוי ומצב כתיבה משלים את המסמכים החסרים. */
async function scan(sql: SQL, layout: SearchIndexLayout, write: boolean) {
  const versionExists = await verifyVersion(sql, layout, write);
  let afterId = '';
  let skippedChangedStories = 0;
  let storyCount = 0;
  let inputTokens = 0;
  const coverage = {
    incompleteStories: 0,
    pendingDocuments: 0,
    obsoleteDocuments: 0,
    documentsByKind: { scenario: 0, principle: 0, expansion: 0, combined: 0 },
    overWordLimit: { principle: 0 },
    maxSourceWords: { scenario: 0, principle: 0, expansion: 0 },
  };

  while (true) {
    const stories = await sql<CatalogStory[]>`
      SELECT id, title, "storyBody", "legalQuestion", "shortAnswer", "summaryAi",
             "conceptsFromIndex", "conceptsAi", expansion
      FROM stories WHERE id > ${afterId} ORDER BY id LIMIT ${STORY_BATCH_SIZE}
    `;
    if (stories.length === 0) break;
    afterId = stories[stories.length - 1].id;
    storyCount += stories.length;

    const stored = versionExists ? await sql<StoredDocument[]>`
      SELECT story_id, kind, part, content_hash, embedding_model, embedding IS NOT NULL AS has_embedding
      FROM story_search_documents
      WHERE index_version = ${STORY_SEARCH_INDEX_ID} AND story_id IN ${sql(stories.map((story) => story.id))}
    ` : [];
    const storedById = new Map<string, StoredDocument[]>();
    for (const document of stored) {
      const bucket = storedById.get(document.story_id) ?? [];
      bucket.push(document);
      storedById.set(document.story_id, bucket);
    }

    const work = stories.map((story) => getWork(story, storedById.get(story.id) ?? [], layout));
    recordCoverage(work, coverage);

    if (write) {
      inputTokens += await embedPending(sql, work);
      skippedChangedStories += await writeWork(sql, work, layout);
      console.error(`Scanned ${storyCount} stories.`);
    }
  }

  return {
    versionExists,
    storyCount,
    ...coverage,
    skippedChangedStories,
    inputTokens,
  };
}

/** קורא את פקודת שורת הפקודה ואת נתוני היעד ומפעיל את הפעולה מול מסד האינדוקס. */
async function main(): Promise<void> {
  const { positionals: [command, ...rest], values } = parseArgs({
    args: process.argv.slice(2),
    allowPositionals: true,
    options: {
      help: { type: 'boolean', short: 'h' },
      layout: { type: 'string' },
    },
  });
  if (values.help) {
    console.log(USAGE);
    return;
  }
  if (rest.length || (command !== 'migrate' && command !== 'status' && command !== 'backfill')) {
    throw new Error(USAGE);
  }
  const databaseUrl = process.env.DIRECT_URL || process.env.DATABASE_URL;
  if (!databaseUrl) throw new Error('Set DIRECT_URL or DATABASE_URL to the application database.');
  if (!/^postgres(?:ql)?:\/\//.test(databaseUrl)) throw new Error('The database URL must be a PostgreSQL URL.');

  const sql = new SQL(databaseUrl);
  try {
    if (command === 'migrate') {
      await sql.file(fileURLToPath(new URL('./migrations/story_search_migration.sql', import.meta.url)));
      await sql.file(fileURLToPath(new URL('./migrations/story_search_layout_migration.sql', import.meta.url)));
      console.log('Story search migration applied.');
      return;
    }

    const layout = SEARCH_INDEX_LAYOUTS.find((name) => name === (values.layout ?? STORY_SEARCH_LAYOUT));
    if (!layout) throw new Error(USAGE);
    const initial = await scan(sql, layout, command === 'backfill');
    const final = command === 'backfill' ? await scan(sql, layout, false) : initial;
    const ready = final.versionExists && final.storyCount > 0 && final.incompleteStories === 0;
    console.log(JSON.stringify({
      indexId: STORY_SEARCH_INDEX_ID,
      model: EMBEDDING_MODEL,
      layout,
      ...final,
      inputTokens: initial.inputTokens,
      skippedChangedStories: initial.skippedChangedStories,
      ready,
    }, null, 2));
    if (command === 'backfill' && !ready) process.exitCode = 1;
  } finally {
    await sql.close();
  }
}

await main().catch((error: unknown) => {
  const message = error instanceof Error ? error.message : 'Search indexing failed';
  const databaseUrl = process.env.DIRECT_URL || process.env.DATABASE_URL;
  console.error(databaseUrl ? message.replaceAll(databaseUrl, '[database URL]') : message);
  process.exitCode = 1;
});
