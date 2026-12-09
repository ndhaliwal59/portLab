# PortLab harness architecture

The live entry point is `.venv/bin/python -m harness.cli init LIBRARY`. A run uses one DigitalOcean droplet and one sequential implementation worker.

## 1. System overview

```mermaid
flowchart LR
    Bake["Image preparation"] --> Image["Verified toolchain snapshot"]
    Init["Laptop · init LIBRARY"] --> VM["DigitalOcean · one job VM"]
    Image --> VM
    VM --> Discover["Prepare reference and discover hotspots"]
    Discover --> Port["Port operations to Rust and verify the candidate"]
    Port --> Finish["Package run evidence and tear down VM"]
    Finish --> Local["Laptop · logs and artifact pickup"]
    Finish --> DB["Postgres · optional log archive"]
```

## 2. Image bake, startup, and controller handoff

```mermaid
flowchart TD
    subgraph Bake["Image preparation · cloud bake"]
        Match{"Matching snapshot available?"}
        Reuse["Reuse snapshot and transfer to region if needed"]
        Build["Boot Ubuntu builder and install locked toolchain"]
        Snap["Scrub builder, shut it down, and snapshot it"]
        Probe["Boot verification VM without package installs"]
        Checks{"Fresh SSH host key, toolchain, and sandbox pass?"}
        Reject["Clean up verification VM and discard unpromoted image"]
        Registry["Register verified image with toolchain fingerprint"]
        Match -->|Yes| Reuse --> Registry
        Match -->|No or rebuild| Build --> Snap --> Probe --> Checks
        Checks -->|Yes| Registry
        Checks -->|No| Reject
    end

    subgraph Laptop["Laptop · init LIBRARY"]
        Init["Require matching verified image"]
        Intake["Resolve test profile and check static intake"]
        Boot["Start one job VM and pin SSH host key"]
        Ready["Wait for cloud-init and bootstrap-ready marker"]
        Upload["Upload current harness source bundle and job request"]
        Handoff{"Remote systemd controller active?"}
        Cleanup["Laptop deletes VM if startup aborts before handoff"]
        Follow["Follow logs and pick up verified artifacts if connected"]
        Init --> Intake --> Boot --> Ready --> Upload --> Handoff
        Handoff -->|Startup aborts| Cleanup
    end

    subgraph VM["Job VM · owns run and teardown after handoff"]
        Setup["Install uploaded source over baked runtime"]
        Run["Prepare project and supervise one worker"]
        Package["Package evidence and capture recovery state where supported"]
        Wait["Wait up to 2 minutes for pickup acknowledgement"]
        Archive["Attempt Postgres log upload if DATABASE_URL is set"]
        Delete["Delete job VM"]
        Setup --> Run --> Package --> Wait --> Archive --> Delete
    end

    Registry --> Init
    Handoff -->|Active| Setup
    Handoff -->|Active| Follow
    Wait -.->|Archive available| Follow
```

A matching image is required before `init` provisions a job VM. The image contains the reusable runtime. Each job uploads the current harness source separately. Once the controller is active, stopping the laptop command ends local log following while the VM continues.

The laptop records the release resolved by static preflight. With `--version`, it also sends that explicit version in the VM request. When omitted, the request leaves the version unset and VM preparation resolves it again. [Image and provisioning code](../harness/cloud.py) · [Image checks](../scripts/portlab_cloud_init.py) · [VM setup](../scripts/portlab_controller.py) · [VM supervision](../harness/portlab_remote.py)

## 3. Candidate verification and repair

```mermaid
flowchart TD
    Ref["Resolve environment, build reference wheel, and run selected upstream tests"]
    Freeze["Profile public workloads, freeze inputs, and plan ranked operation packets"]
    Packet{"Another packet?"}
    Write["Worker edits scoped Python and Rust files using jailed, named tools"]
    Save["Harness checkpoints worker edits on an isolated branch"]
    Diagnose{"Submission and installed-wheel diagnostics pass?"}
    Keep["Retain packet in cumulative candidate"]
    Retry{"Focused packet retry available?"}
    Restore["Restore scoped outputs from last retained state"]
    Skip["Skip packet and continue"]
    Retained{"Any packets retained?"}
    Screen{"Three-pair broad workload screen passes?"}
    Verify{"Rust checks, wheel build, upstream suite, output parity, and native routing pass?"}
    Review{"Retained witnesses replay cleanly and independent model review approves?"}
    Final{"Final paired benchmark passes output, native routing, and performance gates?"}
    Accept["Squash-merge accepted changes and preserve checkpoint history"]
    Repair{"Repair allowance and progress checks permit another attempt?"}
    Fix["Repair from diagnostics or review findings and checkpoint new edits"]
    Promoted{"Repair submission passes validation?"}
    Undo["Restore outputs from before the rejected repair"]
    RepairScreen{"Repair changed the candidate?"}
    End["End without acceptance and retain available evidence"]

    Ref --> Freeze --> Packet
    Packet -->|Yes| Write --> Save --> Diagnose
    Diagnose -->|Pass| Keep --> Packet
    Diagnose -->|Fail| Restore --> Retry
    Retry -->|Yes| Write
    Retry -->|No| Skip --> Packet
    Packet -->|No| Retained
    Retained -->|Yes| Screen
    Retained -->|No| End
    Screen -->|Pass| Verify
    Screen -->|Fail| Repair
    Verify -->|Pass| Review
    Verify -->|Fail| Repair
    Review -->|Approve| Final
    Review -->|Findings or failed replay| Repair
    Final -->|Pass| Accept
    Final -->|Fail| Repair
    Repair -->|Yes| Fix --> Promoted
    Promoted -->|Yes| RepairScreen
    Promoted -->|No| Undo --> Repair
    RepairScreen -->|Yes| Screen
    RepairScreen -->|No| Verify
    Repair -->|No| End
```

The reviewer can run witnesses against the installed reference and candidate wheels. Confirmed regressions become replay checks for later candidates. Final confirmation compares the approved candidate and reference on the frozen workloads using 405 paired process samples per case. The timing receipt binds the results to the wheel, installation, workload, and checkpoint. Provider failures and pauses can exit the loop early. [Workflow orchestration](../harness/project_workflow.py) · [Cumulative loop](../harness/cumulative.py) · [Verification checks](../harness/project_checks.py) · [Review witnesses](../harness/project_review.py)
