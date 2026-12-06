import fs from "node:fs/promises";
import path from "node:path";

export type LogLevel = "INFO" | "WARNING" | "ERROR";

export interface StructuredLogEntry {
  timestamp: string;
  level: LogLevel;
  component: string;
  event: string;
  message: string;
  context?: Record<string, unknown>;
  error?: {
    type: string;
    message: string;
    stack?: string;
  };
}

export class OrchestratorLogger {
  private readonly logsDir: string;
  private readonly component: string;
  private readonly emitStderr: boolean;

  constructor(
    dataDir: string,
    options: { component?: string; emitStderr?: boolean } = {}
  ) {
    this.logsDir = path.join(dataDir, "logs");
    this.component = options.component ?? "orchestrator.cacheController";
    this.emitStderr = options.emitStderr ?? true;
  }

  private async writeEntry(entry: StructuredLogEntry): Promise<void> {
    const line = `${JSON.stringify(entry)}\n`;
    try {
      await fs.mkdir(this.logsDir, { recursive: true });
      await fs.appendFile(path.join(this.logsDir, "orchestrator.log"), line, "utf-8");
      if (entry.level === "WARNING" || entry.level === "ERROR") {
        await fs.appendFile(path.join(this.logsDir, "errors.log"), line, "utf-8");
      }
    } catch {
      // Nunca interrumpir el flujo principal por un fallo secundario al escribir logs.
    }

    if (this.emitStderr) {
      process.stderr.write(
        `${entry.timestamp} [${entry.level}] ${entry.component} (${entry.event}): ${entry.message}\n`
      );
    }
  }

  public async info(
    event: string,
    message: string,
    context?: Record<string, unknown>
  ): Promise<void> {
    await this.writeEntry({
      timestamp: new Date().toISOString(),
      level: "INFO",
      component: this.component,
      event,
      message,
      ...(context && Object.keys(context).length > 0 ? { context } : {}),
    });
  }

  public async warn(
    event: string,
    message: string,
    context?: Record<string, unknown>
  ): Promise<void> {
    await this.writeEntry({
      timestamp: new Date().toISOString(),
      level: "WARNING",
      component: this.component,
      event,
      message,
      ...(context && Object.keys(context).length > 0 ? { context } : {}),
    });
  }

  public async error(
    event: string,
    message: string,
    error: unknown,
    context?: Record<string, unknown>
  ): Promise<void> {
    const errObj =
      error instanceof Error
        ? {
            type: error.name,
            message: error.message,
            stack: error.stack,
          }
        : {
            type: "UnknownError",
            message: String(error),
          };

    await this.writeEntry({
      timestamp: new Date().toISOString(),
      level: "ERROR",
      component: this.component,
      event,
      message,
      ...(context && Object.keys(context).length > 0 ? { context } : {}),
      error: errObj,
    });
  }
}
