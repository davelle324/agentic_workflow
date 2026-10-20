---
description: Task list and local plan file rules for orchestrated agents
mode: subagent
---
# Task Management Rules for Orchestrated Agents

## Overview

All orchestrated multi-agent workflows now **MUST** use task lists and local plan files to track progress and provide visibility.

## Mandatory Workflow

### 1. After Research Phase

The Orchestrator **MUST**:

1. **Create `plan.md`** in the project root with:
   - Task breakdown
   - Implementation steps
   - Files to modify
   - Testing strategy
   - Success criteria

2. **Create task list** using TaskCreate for each step from Researcher's "Task Breakdown" section

### 2. During Coder Phase

The Coder **MUST**:

1. Use `TaskList` to see pending tasks
2. Use `TaskUpdate` to mark task `in_progress` before starting
3. Implement the task
4. Use `TaskUpdate` to mark task `completed` after finishing
5. Repeat for each task

### 3. During Writer/Tester/Security Phases

Each agent **MUST** update relevant tasks to `completed` status after their work.

### 4. After Successful Completion

The Orchestrator **MUST**:

1. Delete `plan.md` using `rm plan.md`
2. Output final summary with all tasks marked complete

### 5. On Failure

The Orchestrator **MUST**:

- Keep `plan.md` for debugging
- Report which tasks failed

## Benefits

✅ **User visibility**: User can see progress in real-time via task list
✅ **Plan visibility**: User can read `plan.md` to understand the approach
✅ **Clean workspace**: `plan.md` auto-deleted on success
✅ **Debugging**: `plan.md` preserved on failure for analysis
✅ **Accountability**: Clear tracking of what's done vs pending

## Example Flow

```
User: "Add feature X"
  ↓
Orchestrator starts
  ↓
Manager routes
  ↓
Researcher analyzes
  → Outputs "Task Breakdown" section
  ↓
Orchestrator creates:
  - plan.md (in project root)
  - Task #1: "Do step 1"
  - Task #2: "Do step 2"
  - Task #3: "Do step 3"
  ↓
Coder implements:
  - TaskUpdate #1 → in_progress
  - [implements step 1]
  - TaskUpdate #1 → completed
  - TaskUpdate #2 → in_progress
  - [implements step 2]
  - TaskUpdate #2 → completed
  - TaskUpdate #3 → in_progress
  - [implements step 3]
  - TaskUpdate #3 → completed
  ↓
Writer/Tester/Security run
  - Each marks relevant tasks complete
  ↓
Orchestrator completes:
  - Bash: rm plan.md
  - Output: All 3 tasks completed ✓
```

## Modified Agent Files

- `/home/$USER/.claude/agents/orchestrator.md` - Added task management rules and plan.md lifecycle
- `/home/$USER/.claude/agents/researcher.md` - Added "Task Breakdown" section to output
- `/home/$USER/.claude/agents/coder.md` - Added mandatory TaskUpdate calls

## User Experience

When you give a task to Claude with orchestration enabled:

1. You'll see the task list appear after research phase
2. You can open `plan.md` to see the detailed plan
3. You'll see tasks check off as work progresses: ⏳ → ✅
4. On success, `plan.md` disappears automatically
5. On failure, `plan.md` stays for you to review

## Enforcement

These rules are **MANDATORY** and enforced in the agent definitions. The orchestrator will fail if:
- No task list is created after research
- No plan.md is created
- Tasks are not updated during work
- plan.md is not deleted on success
