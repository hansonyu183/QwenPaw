import { BASE_URL } from "@/lib/base-path";
import {
  parseBlogMarkdown,
  type ParsedBlogPost,
} from "@/lib/parseBlogMarkdown";

const DEVELOPER_DAY_COLLECTION_SLUG = "qwenpaw-developer-day-collection";

export async function fetchBlogPost(
  slug: string,
  isZh: boolean,
): Promise<ParsedBlogPost | null> {
  const langSuffix = isZh ? "zh" : "en";
  let response = await fetch(`${BASE_URL}blog/${slug}.${langSuffix}.md`);
  if (!response.ok && isZh) {
    response = await fetch(`${BASE_URL}blog/${slug}.en.md`);
  }
  if (!response.ok) return null;
  const md = await response.text();
  if (!md.trimStart().startsWith("---")) return null;
  return parseBlogMarkdown(md, {
    sessionList: slug === DEVELOPER_DAY_COLLECTION_SLUG,
  });
}
