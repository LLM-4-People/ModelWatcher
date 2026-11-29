// One result collector for all harnesses. Owns value formatting, the stable
// METRIC | VALUE | BUDGET | RESULT table, JSON artifact writing, and the exit
// code. Entry points only call add()/note()/finish().
import fs from 'node:fs';
import path from 'node:path';
import { ARTIFACT_DIR } from './config.mjs';

function formatBytes(bytes) {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${Math.round(bytes)} B`;
}

function formatValue(value, unit) {
  if (value == null || !Number.isFinite(value)) return 'n/a';
  switch (unit) {
    case 'ms':
      return `${value.toFixed(1)} ms`;
    case 'bytes':
      return formatBytes(value);
    case 'mb':
      return `${value.toFixed(1)} MB`;
    case 'fps':
      return `${value.toFixed(1)} fps`;
    case 'ratio':
      return value.toFixed(3);
    case 'nodes':
    case 'count':
    default:
      return String(Math.round(value));
  }
}

function formatBudget(budget, direction, unit) {
  if (budget == null) return '-';
  const op = direction === 'min' ? '>=' : '<=';
  return `${op} ${formatValue(budget, unit)}`;
}

function formatDuration(ms) {
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${Math.round(ms)} ms`;
}

export class Report {
  constructor(name, { baseUrl, argv = [] } = {}) {
    this.name = name;
    this.baseUrl = baseUrl || '';
    this.argv = argv;
    this.startedAt = new Date();
    this.finishedAt = null;
    this.stamp = this.startedAt.toISOString().replace(/[:.]/g, '-');
    this.rows = [];
    this.notes = [];
    this.details = {};
    this.error = null;
    this.artifactPath = null;
    this.sidecars = [];
  }

  /**
   * Register one measured value.
   * direction 'max' => value must be <= budget; 'min' => value must be >=.
   * With budget === null the row is informational and never fails.
   */
  add({
    id,
    label = id,
    value,
    unit = 'ms',
    budget = null,
    direction = 'max',
    required = true,
    note = '',
  }) {
    let status;
    if (budget == null) status = 'INFO';
    else if (value == null || !Number.isFinite(value)) status = required ? 'FAIL' : 'SKIP';
    else if (direction === 'min') status = value >= budget ? 'PASS' : 'FAIL';
    else status = value <= budget ? 'PASS' : 'FAIL';

    this.rows.push({
      id,
      label,
      value: value == null || !Number.isFinite(value) ? null : value,
      unit,
      budget,
      direction,
      required,
      status,
      note,
    });
    return status;
  }

  note(text) {
    if (text) this.notes.push(String(text));
  }

  setError(error) {
    this.error = {
      message: String(error?.message || error),
      stack: error?.stack ? String(error.stack) : null,
    };
  }

  get failed() {
    return Boolean(this.error) || this.rows.some((row) => row.status === 'FAIL');
  }

  get exitCode() {
    return this.failed ? 1 : 0;
  }

  tableText() {
    const headers = ['METRIC', 'VALUE', 'BUDGET', 'RESULT'];
    const body = this.rows.map((row) => [
      row.label,
      formatValue(row.value, row.unit),
      formatBudget(row.budget, row.direction, row.unit),
      row.status,
    ]);
    const widths = headers.map((h, i) =>
      Math.max(h.length, ...body.map((cells) => cells[i].length)),
    );
    const line = (cells) =>
      cells.map((cell, i) => cell.padEnd(widths[i])).join('  ').trimEnd();
    return [line(headers), widths.map((w) => '-'.repeat(w)).join('  '), ...body.map(line)].join('\n');
  }

  writeSidecar(suffix, content) {
    fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
    const file = path.join(ARTIFACT_DIR, `${this.name}-${this.stamp}-${suffix}`);
    const text = typeof content === 'string' ? content : `${JSON.stringify(content, null, 2)}\n`;
    fs.writeFileSync(file, text);
    this.sidecars.push(file);
    return file;
  }

  print() {
    this.finishedAt = this.finishedAt || new Date();
    console.log(`\n${this.name}`);
    console.log(`target: ${this.baseUrl}`);
    console.log(
      `elapsed: ${formatDuration(this.finishedAt.getTime() - this.startedAt.getTime())}` +
      `   budgets: ${this.rows.filter((r) => r.budget != null).length}`,
    );
    console.log('');
    console.log(this.tableText());

    const skipped = this.rows.filter((r) => r.status === 'SKIP');
    const failed = this.rows.filter((r) => r.status === 'FAIL');
    if (failed.length) {
      console.log('');
      for (const row of failed) {
        console.log(`FAIL ${row.label}: ${formatValue(row.value, row.unit)}` +
          (row.budget != null ? ` (budget ${formatBudget(row.budget, row.direction, row.unit)})` : '') +
          (row.note ? ` - ${row.note}` : ''));
      }
    }
    if (skipped.length) {
      console.log('');
      for (const row of skipped) {
        console.log(`SKIP ${row.label}${row.note ? `: ${row.note}` : ''}`);
      }
    }
    if (this.notes.length) {
      console.log('');
      for (const note of this.notes) console.log(`note: ${note}`);
    }
    if (this.error) {
      console.log('');
      console.log(`ERROR: ${this.error.message}`);
    }
  }

  writeArtifact() {
    this.finishedAt = this.finishedAt || new Date();
    fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
    const file = path.join(ARTIFACT_DIR, `${this.name}-${this.stamp}.json`);
    const payload = {
      name: this.name,
      target: this.baseUrl,
      startedAt: this.startedAt.toISOString(),
      finishedAt: this.finishedAt.toISOString(),
      elapsedMs: this.finishedAt.getTime() - this.startedAt.getTime(),
      argv: this.argv,
      node: process.version,
      platform: process.platform,
      pass: !this.failed,
      error: this.error,
      results: this.rows,
      notes: this.notes,
      sidecars: this.sidecars,
      details: this.details,
    };
    fs.writeFileSync(file, `${JSON.stringify(payload, null, 2)}\n`);
    this.artifactPath = file;
    return file;
  }

  finish() {
    this.print();
    const artifact = this.writeArtifact();
    console.log(`\nartifact: ${artifact}`);
    for (const file of this.sidecars) console.log(`sidecar: ${file}`);
    return this.exitCode;
  }
}
