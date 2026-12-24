import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";

// The worker writes these files in a real run and the browser opens them from Run evidence.
test("run output markup cannot execute script or read project APIs", async ({
  page,
  context,
  request,
}) => {
  test.setTimeout(90000);
  const script = (name: string) =>
    `<script>document.documentElement.dataset.ran = "yes"; fetch("/api/projects?artifact=${name}")</script>`;
  const outputs = {
    "report.html": `<!doctype html><title>Run report</title>${script("report.html")}`,
    "figure.svg": `<svg xmlns="http://www.w3.org/2000/svg" width="40" height="30"><rect width="40" height="30"/>${script("figure.svg")}</svg>`,
    "notes.txt": "validation loss 0.25",
  };
  const created = await request.post("/api/projects", {
    data: {
      name: `Run output isolation ${Date.now()}`,
      mode: "manual",
      budget: { allow_paid: false },
    },
  });
  expect(created.ok()).toBeTruthy();
  const project = await created.json();
  try {
    const graph = await (
      await request.get(`/api/projects/${project.id}/graph`)
    ).json();
    const added = await request.post(
      `/api/projects/${project.id}/graph/commands`,
      {
        data: {
          request_id: crypto.randomUUID(),
          expected_revision: graph.revision,
          operation: "add_node",
          params: {
            type: "experiment",
            title: "Write run outputs",
            config: {
              kind: "command",
              command: [
                "/bin/sh",
                "-c",
                'while [ $# -gt 0 ]; do printf %s "$2" > "$1"; shift 2; done',
                "sh",
                ...Object.entries(outputs).flat(),
              ],
            },
          },
        },
      },
    );
    expect(added.ok()).toBeTruthy();
    const node = (await added.json()).graph.nodes[0];
    const submitted = await request.post(`/api/nodes/${node.id}/run`, {
      data: { request_id: crypto.randomUUID() },
    });
    expect(submitted.ok()).toBeTruthy();
    const run = await submitted.json();
    await expect
      .poll(
        async () =>
          (await (await request.get(`/api/runs/${run.id}`)).json()).status,
        { timeout: 45000 },
      )
      .toBe("completed");

    const artifactReads: string[] = [];
    context.on("request", (value) => {
      if (new URL(value.url()).searchParams.has("artifact"))
        artifactReads.push(value.url());
    });
    await page.goto(`/projects/${project.id}/runs?run=${run.id}`);
    const evidence = page.locator(".run-evidence");
    await evidence.getByText("Evidence and recovery", { exact: true }).click();
    await evidence.getByText(/^Output files/).click();

    // Passive outputs still open in a tab.
    const opened = page.waitForEvent("popup");
    await evidence.getByRole("link", { name: "notes.txt" }).click();
    await expect((await opened).locator("body")).toHaveText(
      outputs["notes.txt"],
    );

    for (const name of ["report.html", "figure.svg"] as const) {
      const pending = page.waitForEvent("download", { timeout: 10000 });
      await evidence.getByRole("link", { name }).click();
      const download = await pending.catch(() => null);
      expect(artifactReads).toEqual([]);
      expect(download?.suggestedFilename()).toBe(name);
      expect(await readFile((await download!.path())!, "utf8")).toBe(
        outputs[name],
      );
    }

    // The sandbox also holds if something displays a file sent as an attachment.
    const displayed = await context.newPage();
    await displayed.route("**/download?*", async (route) => {
      const response = await route.fetch();
      const headers = response.headers();
      delete headers["content-disposition"];
      await route.fulfill({ response, headers });
    });
    for (const name of ["report.html", "figure.svg"]) {
      const path = `${run.output_path}/workspace/${name}`;
      await displayed.goto(
        `/api/projects/${project.id}/download?path=${encodeURIComponent(path)}`,
      );
      await expect(displayed.locator("script")).toHaveCount(1);
      await expect(displayed.locator(":root")).not.toHaveAttribute(
        "data-ran",
        "yes",
      );
    }
    expect(artifactReads).toEqual([]);

    // In-app previews embed the figure as an image, which never runs its script.
    await page.goto(`/projects/${project.id}/files`);
    await page
      .locator(".file-tree")
      .getByRole("button", { name: "figure.svg" })
      .click();
    await expect(page.locator(".file-image img")).toHaveJSProperty(
      "naturalWidth",
      40,
    );
    expect(artifactReads).toEqual([]);
  } finally {
    await request.delete(`/api/projects/${project.id}`);
  }
});
