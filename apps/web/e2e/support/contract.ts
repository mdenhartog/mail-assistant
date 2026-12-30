import { readFileSync } from "node:fs";

/**
 * Checks a stub body against the OpenAPI document of the real api, so a stub cannot drift from it. It knows the schema
 * keywords the document uses and throws on any other one: a keyword that is not checked would make the test say too much.
 */
interface Schema {
  $ref?: string;
  anyOf?: Schema[];
  type?: string;
  enum?: unknown[];
  const?: unknown;
  properties?: Record<string, Schema>;
  required?: string[];
  additionalProperties?: boolean | Schema;
  items?: Schema;
  minimum?: number;
  maximum?: number;
  minLength?: number;
  maxLength?: number;
  minItems?: number;
  maxItems?: number;
  pattern?: string;
  format?: string;
}

interface Operation {
  responses: Record<string, { content?: Record<string, { schema: Schema }> }>;
}

interface OpenApi {
  paths: Record<string, Record<string, Operation>>;
  components: { schemas: Record<string, Schema> };
}

const API = JSON.parse(readFileSync(new URL("../../../../docs/api/openapi.json", import.meta.url), "utf8")) as OpenApi;
const NOTES = new Set(["title", "description", "default", "examples"]);
const CHECKED = new Set([
  "$ref", "anyOf", "type", "enum", "const", "properties", "required", "additionalProperties", "items", "minimum", "maximum",
  "minLength", "maxLength", "minItems", "maxItems", "pattern", "format",
]);
const FORMATS: Record<string, RegExp> = {
  uuid: /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i,
  "date-time": /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$/,
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

const TYPES: Record<string, (value: unknown) => boolean> = {
  null: (value) => value === null,
  string: (value) => typeof value === "string",
  boolean: (value) => typeof value === "boolean",
  number: (value) => typeof value === "number",
  integer: (value) => Number.isInteger(value),
  array: (value) => Array.isArray(value),
  object: isRecord,
};

function objectProblems(schema: Schema, value: Record<string, unknown>, at: string): string[] {
  const known = schema.properties ?? {};
  const missing = (schema.required ?? []).filter((key) => !(key in value)).map((key) => `${at}.${key} is missing`);
  const wrong = Object.entries(value).flatMap(([key, one]) => {
    const property = known[key] ?? (isRecord(schema.additionalProperties) ? schema.additionalProperties : undefined);
    if (property !== undefined) {
      return problems(property, one, `${at}.${key}`);
    }
    return schema.additionalProperties === false ? [`${at}.${key} is not in the contract`] : [];
  });
  return [...missing, ...wrong];
}

function outside(size: number, low: number | undefined, high: number | undefined): boolean {
  return size < (low ?? -Infinity) || size > (high ?? Infinity);
}

function textProblems(schema: Schema, value: string, at: string): string[] {
  const format = schema.format === undefined ? undefined : FORMATS[schema.format];
  if (schema.format !== undefined && format === undefined) {
    throw new Error(`${at}: the format ${schema.format} is not checked here yet`);
  }
  const fits = [format, schema.pattern === undefined ? undefined : new RegExp(schema.pattern, "u")].every((test) => test?.test(value) ?? true);
  return fits && !outside(value.length, schema.minLength, schema.maxLength) ? [] : [`${at} is not a valid text`];
}

function valueProblems(schema: Schema, value: unknown, at: string): string[] {
  if (typeof value === "string") {
    return textProblems(schema, value, at);
  }
  if (typeof value === "number") {
    return outside(value, schema.minimum, schema.maximum) ? [`${at} is out of range`] : [];
  }
  if (Array.isArray(value)) {
    const size = outside(value.length, schema.minItems, schema.maxItems) ? [`${at} has the wrong length`] : [];
    return [...size, ...value.flatMap((one: unknown, index) => (schema.items ? problems(schema.items, one, `${at}[${String(index)}]`) : []))];
  }
  return isRecord(value) ? objectProblems(schema, value, at) : [];
}

function resolve(ref: string): Schema {
  const found = API.components.schemas[ref.replace("#/components/schemas/", "")];
  if (found === undefined) {
    throw new Error(`${ref} is not in the document`);
  }
  return found;
}

function refuseUnknownKeywords(schema: Schema, at: string): void {
  const unknown = Object.keys(schema).filter((key) => !CHECKED.has(key) && !NOTES.has(key));
  if (unknown.length > 0) {
    throw new Error(`${at}: the schema keyword ${unknown.join(", ")} is not checked here yet`);
  }
}

function plainProblems(schema: Schema, value: unknown, at: string): string[] {
  if (schema.type !== undefined && TYPES[schema.type]?.(value) !== true) {
    return [`${at} is not of type ${schema.type}`];
  }
  const fixed = "const" in schema ? [schema.const] : schema.enum;
  return fixed?.includes(value) === false ? [`${at} is not one of the allowed values`] : valueProblems(schema, value, at);
}

/** Every way in which `value` breaks `schema`; empty when it is valid. */
function problems(schema: Schema, value: unknown, at: string): string[] {
  refuseUnknownKeywords(schema, at);
  if (schema.$ref !== undefined) {
    return problems(resolve(schema.$ref), value, at);
  }
  if (schema.anyOf !== undefined) {
    const tries = schema.anyOf.map((option) => problems(option, value, at));
    return tries.some((found) => found.length === 0) ? [] : tries.flat();
  }
  return plainProblems(schema, value, at);
}

/** "/api/plan/:id/move-back" of a stub is "/api/plan/{plan_id}/move-back" in the document. */
function operationOf(method: string, stubPath: string): Operation {
  const path = Object.keys(API.paths).find((known) => known.replaceAll(/\{[^}]+\}/g, ":id") === stubPath);
  const operation = path === undefined ? undefined : API.paths[path]?.[method.toLowerCase()];
  if (operation === undefined) {
    throw new Error(`${method} ${stubPath} is not in the contract`);
  }
  return operation;
}

/** What a stub sent: the media type decides which schema of the document counts. */
export interface Answer {
  status: number;
  type?: string | undefined;
  body?: unknown;
}

/** Every way in which a stubbed answer differs from what the api may return; empty when it is valid. */
export function contractProblems(method: string, stubPath: string, { status, type, body }: Answer): string[] {
  const response = operationOf(method, stubPath).responses[String(status)];
  if (response === undefined) {
    return [`${method} ${stubPath} never answers ${String(status)}`];
  }
  if (type === undefined) {
    return response.content === undefined ? [] : [`${method} ${stubPath} answers ${String(status)} with a body`];
  }
  const schema = response.content?.[type]?.schema;
  return schema === undefined ? [`${method} ${stubPath} never answers ${String(status)} with ${type}`] : problems(schema, body, "body");
}
