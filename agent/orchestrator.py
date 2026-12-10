import json
from openai_client import client
from agent.tool_registry import tools
from agent.tool_executor import execute_tool
from agent.planner import create_plan
from agent.task_manager import TaskManager
from agent.task_validator import validate_retrieval
from agent.task_evaluator import evaluate_task, is_evaluation_acceptable

MAX_TASK_RETRIES = 2


# Coordinates the complete agent workflow.
def run_agent(user_input):

    # Step 1: Generate the execution plan.
    plan = create_plan(user_input)

    # Step 2: Initialize the Task Manager.
    task_manager = TaskManager(plan)

    final_result = None

    # Step 3: Execute tasks until the plan is complete.
    while not task_manager.is_complete():

        next_task = task_manager.get_next_task()

        if next_task is None:
            break

        print(f"\nExecuting Task {next_task.task_id}")
        print(next_task.description)
        print(f"Completion criteria: {next_task.completion_criteria}")

        task_manager.mark_processing(next_task.task_id)

        # Retrieve dependency results and their original evidence.
        dependency_results = []
        dependency_evidence = []

        for dependency_id in next_task.depends_on:

            dependency_task = task_manager.get_task(dependency_id)

            dependency_evidence.append(dependency_task.result)

            dependency_evidence.extend(
                dependency_task.result.get("dependency_evidence", [])
            )

            dependency_results.append(
                f"Task {dependency_id} response:\n"
                f'{dependency_task.result["response"]}\n\n'
                f"Task {dependency_id} execution evidence:\n"
                f'{dependency_task.result["execution_results"]}'
            )

        # Prepare the original execution context.
        # This context remains unchanged across retries.
        base_task_input = (
            f"Original user request:\n{user_input}\n\n"
            f"Current task:\n{next_task.description}\n\n"
            f"Expected completion criteria:\n"
            f"{next_task.completion_criteria}\n\n"
            f"Previous task results:\n"
            f'{"\n\n".join(dependency_results)}\n\n'
            "Complete only the current task. "
            "Use the available tools when necessary. "
            "Do not attempt to execute future tasks."
        )

        # Holds feedback from only the latest rejected attempt.
        retry_context = None

        # Track all attempts for this task.
        attempt_history = []

        # Track the final accepted result.
        task_completed = False
        task_failure = None

        # The initial execution plus the permitted retries.
        for attempt in range(MAX_TASK_RETRIES + 1):

            attempt_number = attempt + 1

            # Build a fresh input for every attempt.
            task_input = base_task_input

            if retry_context is not None:
                task_input += f"\n\n{retry_context}"

            print(
                f"\nTask {next_task.task_id} "
                f"- Attempt {attempt_number}/"
                f"{MAX_TASK_RETRIES + 1}"
            )

            try:

                # Execute the task.
                execution = run_tool_loop(task_input)

                result = execution["response"]
                execution_results = execution["execution_results"]

                # Check for failed tool executions.
                failed_tools = [
                    tool_result
                    for tool_result in execution_results
                    if not tool_result["success"]
                ]

                if failed_tools:

                    error_messages = [
                        f"{tool_result['tool_name']}: " f"{tool_result['error']}"
                        for tool_result in failed_tools
                    ]

                    task_failure = "; ".join(error_messages)
                    print("\nTool execution errors:")

                    for error_message in error_messages:
                        print(f"  - {error_message}")

                    attempt_history.append(
                        {
                            "attempt": attempt_number,
                            "response": result,
                            "execution_results": execution_results,
                            "status": "failed",
                            "error": task_failure,
                        }
                    )

                    print(
                        f"Task {next_task.task_id} failed "
                        "due to tool execution errors."
                    )

                    break

                # Initialize validation and evaluation records.
                validation = None
                evaluation = None

                # Deterministic validation for retrieval tasks.
                if next_task.task_type == "retrieval":

                    print(f"\nValidating Task {next_task.task_id}...")

                    validation = validate_retrieval(
                        task=next_task, execution_results=execution_results
                    )

                    print("\nValidation checks:")

                    for check in validation["checks"]:
                        print(f"  [PASS] {check}")

                    if not validation["valid"]:

                        print("\nValidation errors:")

                        for error_message in validation["errors"]:
                            print(f"  [FAIL] {error_message}")

                        task_failure = "Validation failed: " + "; ".join(
                            validation["errors"]
                        )

                        attempt_history.append(
                            {
                                "attempt": attempt_number,
                                "response": result,
                                "execution_results": execution_results,
                                "validation": validation,
                                "status": "failed",
                                "error": task_failure,
                            }
                        )

                        print(f"\nTask {next_task.task_id} " "failed validation.")

                        break

                    print("\nRetrieval validation passed.")

                # LLM evaluation for analysis and synthesis tasks.
                elif next_task.task_type in ["analysis", "synthesis"]:

                    print(f"\nEvaluating Task {next_task.task_id}...")

                    evaluation = evaluate_task(
                        task=next_task,
                        request=user_input,
                        evidence=dependency_evidence,
                        output=result,
                    )

                    print("\nEvaluation result:")
                    print(f"Score: {evaluation.score}/100")
                    print(f"Reason: {evaluation.reason}")

                    if evaluation.missing_requirements:

                        print("\nMissing requirements:")

                        for item in evaluation.missing_requirements:
                            print(f"  - {item}")

                    if evaluation.unsupported_claims:

                        print("\nUnsupported claims:")

                        for item in evaluation.unsupported_claims:
                            print(f"  - {item}")

                    if evaluation.overgeneralisations:

                        print("\nOvergeneralisations:")

                        for item in evaluation.overgeneralisations:
                            print(f"  - {item}")

                    if evaluation.unqualified_interpretations:

                        print("\nUnqualified interpretations:")

                        for item in evaluation.unqualified_interpretations:
                            print(f"  - {item}")

                    if evaluation.valid_interpretations:

                        print("\nAccepted interpretations:")

                        for item in evaluation.valid_interpretations:
                            print(f"  - {item}")

                    if evaluation.suggested_corrections:

                        print("\nSuggested corrections:")

                        for item in evaluation.suggested_corrections:
                            print(f"  - {item}")

                    # Determine whether evaluation passes.
                    evaluation_accepted = is_evaluation_acceptable(evaluation)

                    # Record the evaluation attempt.
                    attempt_history.append(
                        {
                            "attempt": attempt_number,
                            "response": result,
                            "execution_results": execution_results,
                            "evaluation": evaluation.model_dump(),
                            "status": ("passed" if evaluation_accepted else "rejected"),
                        }
                    )

                    # Accept the task if evaluation passes.
                    if evaluation_accepted:

                        print("\nLLM evaluation passed.")

                    else:

                        print(f"\nTask {next_task.task_id} " "failed evaluation.")

                        # Check whether retries remain.
                        if attempt < MAX_TASK_RETRIES:

                            feedback = {
                                "score": evaluation.score,
                                "reason": evaluation.reason,
                                "missing_requirements": (
                                    evaluation.missing_requirements
                                ),
                                "unsupported_claims": (evaluation.unsupported_claims),
                                "overgeneralisations": (evaluation.overgeneralisations),
                                "unqualified_interpretations": (
                                    evaluation.unqualified_interpretations
                                ),
                                "valid_interpretations": (
                                    evaluation.valid_interpretations
                                ),
                                "suggested_corrections": (
                                    evaluation.suggested_corrections
                                ),
                            }

                            print(f"\nRetrying Task {next_task.task_id}...")

                            # Prepare feedback for the next attempt.
                            # Only the latest feedback is retained.
                            retry_context = (
                                "PREVIOUS ATTEMPT FEEDBACK:\n"
                                f"{json.dumps(feedback, indent=2)}\n\n"
                                "PREVIOUS OUTPUT:\n"
                                f"{result}\n\n"
                                "REVISION INSTRUCTIONS:\n"
                                "Your previous output failed evaluation. "
                                "Revise it using the latest evaluator feedback.\n\n"
                                "1. Address every missing requirement.\n"
                                "2. Correct unsupported factual claims or "
                                "remove them.\n"
                                "3. Narrow overgeneralisations to what the "
                                "evidence supports.\n"
                                "4. Qualify interpretations that were "
                                "presented as established facts.\n"
                                "5. Preserve valid interpretations that are "
                                "grounded in evidence.\n"
                                "6. Use the suggested corrections where "
                                "appropriate, but do not blindly follow "
                                "suggestions that contradict the evidence.\n"
                                "7. Do not invent information or make "
                                "assumptions beyond the supplied evidence.\n"
                                "8. Produce a complete revised answer "
                                "satisfying the original task criteria."
                            )

                            # Continue to the next attempt.
                            continue

                        # No retries remain.
                        task_failure = (
                            f"Evaluation failed after "
                            f"{attempt_number} attempts. "
                            f"Score: {evaluation.score}/100. "
                            f"Reason: {evaluation.reason}"
                        )

                        break

                # Preserve the complete task execution record.
                task_result = {
                    "response": result,
                    "execution_results": execution_results,
                    "validation": validation,
                    "evaluation": (evaluation.model_dump() if evaluation else None),
                    "dependency_evidence": dependency_evidence,
                    "attempt_history": attempt_history,
                }

                # Save the result and mark the task completed.
                task_manager.mark_completed(next_task.task_id, task_result)

                final_result = result
                task_completed = True

                print(f"Task {next_task.task_id} completed.")

                break

            except Exception as error:

                task_failure = str(error)

                attempt_history.append(
                    {
                        "attempt": attempt_number,
                        "status": "error",
                        "error": task_failure,
                    }
                )

                print(f"Task {next_task.task_id} " f"encountered an error: {error}")

                break

        # Mark the task failed only after the retry loop ends.
        if not task_completed:

            task_manager.mark_failed(
                next_task.task_id, task_failure or "Task execution failed."
            )

            print(f"\nTask {next_task.task_id} " "failed after its available attempts.")

    # Step 4: Report execution progress.
    progress = task_manager.get_progress()

    print("\nExecution progress:")
    print(progress)

    if not task_manager.is_successful():

        return (
            "Workflow finished with incomplete tasks.\n\n"
            f"Execution progress: {progress}\n\n"
            f"Last available result: {final_result}"
        )

    return final_result


# Handles model interaction and individual tool executions.
def run_tool_loop(user_input):

    response = client.responses.create(
        model="gpt-5.4-mini", tools=tools, tool_choice="auto", input=user_input
    )

    # Stores execution information for the application.
    execution_results = []

    while True:

        tool_outputs = []

        for item in response.output:

            if item.type == "function_call":

                execution = execute_tool(item)

                # Preserve the complete execution result.
                execution_results.append(
                    {
                        "tool_name": execution["tool_name"],
                        "success": execution["success"],
                        "result": execution["result"],
                        "error": execution["error"],
                    }
                )

                # Send only the OpenAI-compatible output to the model.
                tool_outputs.append(execution["tool_output"])

        # Return when the model has no more tool calls.
        if not tool_outputs:
            return {
                "response": response.output_text,
                "execution_results": execution_results,
            }

        response = client.responses.create(
            model="gpt-5.4-mini", previous_response_id=response.id, input=tool_outputs
        )


if __name__ == "__main__":

    result = run_agent(
        "Investigate the five most recent open issues in facebook/react, "
        "identify recurring problems, and summarize them."
    )

    print("\n========== FINAL REPORT ==========\n")
    print(result)
