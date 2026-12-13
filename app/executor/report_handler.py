# app/executor/report_handler.py
"""
报告处理模块
- 上传报告到测试平台
- 构建上报结果数据
- 解析 HTML 报告提取失败信息
"""
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from bs4 import BeautifulSoup, Tag
from app.clients.test_platform_client import (
    test_platform_client,
    MAX_FAIL_STEP_LENGTH,
)
from app.executor.pytest_runner import pytest_runner
from app.utils.logger import logger


class ReportHandler:
    """报告处理器"""

    # 报告存在但没解析到任何失败信息时的占位原因
    _NO_FAILURE_PARSED = "报告存在但未解析到失败信息"

    async def process_report(
        self,
        task_project_id: str,
        round: int,
        testcase_block_id: str,
        repo_path: Path,
        testcase_number: str,
        testcase_uri: str,
        exec_result: Dict,
        task_name: str = "",
        case_name: str = ""
    ) -> Dict:
        """
        处理测试报告
        返回上报用的结果数据
        """
        # 查找报告文件
        report_file = pytest_runner.find_report_file(repo_path, testcase_number)

        report_url = ""

        # 上传报告（成功与失败都上报任务名、用例名）
        if report_file:
            report_url = await test_platform_client.upload_report(
                task_project_id=task_project_id,
                round=round,
                testcase_block_id=testcase_block_id,
                report_file=report_file,
                task_name=task_name,
                case_name=case_name
            )
            if report_url:
                logger.info(f"报告上传成功: {report_url}")
            else:
                logger.warning("报告上传失败")

        # 构建上报结果
        # Result: 0成功 1失败 2部分失败 3执行机不可用 4阻塞
        result_code = "0" if exec_result.get('success') else "1"

        result_data = {
            "BeginTime": str(exec_result.get('begin_time', '')),
            "EndTime": str(exec_result.get('end_time', '')),
            "FailureCauseType": "",
            "Result": result_code,
            "errorReason": "",
            "failureCause": exec_result.get('error', '')[:1024] if not exec_result.get('success') else "",
            "caseLogUri": report_url[:255] if report_url else "",
            "tcid": testcase_uri  # 使用 testcase.uri 作为 tcid
        }

        return result_data

    async def report_failure(
        self,
        task_project_id: str,
        task_name: str,
        case_name: str,
        round: int,
        testcase_block_id: str,
        repo_path: Path,
        testcase_number: str,
        report_url: Optional[str] = None
    ) -> bool:
        """
        上报失败详情

        Args:
            task_project_id: 任务项目ID
            task_name: 任务名称
            case_name: 用例名称
            round: 轮次
            testcase_block_id: 用例块ID
            repo_path: 仓库路径
            testcase_number: 测试用例编号（用于查找报告）
            report_url: 报告URL

        Returns:
            bool: 上报是否成功
        """
        # 查找并解析 HTML 报告
        report_file = pytest_runner.find_report_file(repo_path, testcase_number)

        if report_file:
            fail_info = self.parse_html_report(report_file)
        else:
            fail_info = {
                "caseFailStep": "",
                "caseFailLog": "",
                "failReason": "HTML日志不存在"
            }

        return await test_platform_client.report_fail(
            task_project_id=task_project_id,
            task_name=task_name,
            case_name=case_name,
            case_fail_step=fail_info["caseFailStep"],
            case_fail_log=fail_info["caseFailLog"],
            fail_reason=fail_info["failReason"],
            round=round,
            testcase_block_id=testcase_block_id,
            log_url=report_url
        )

    def parse_html_report(self, html_path: Path) -> Dict:
        """
        从 HTML 报告提取失败信息

        报告由 testcase 框架的 HTMLReportGenerator 生成，对应结构：
        - div.row.fail：失败的操作行（原子操作，以及失败的业务方法自身），.r-method 是步骤名
        - .err-box：失败行展开详情里的错误信息，.type-badge 是失败类型，.v 是错误内容
        - div.error-entry .err-body：错误条目，用例的完整报错（pytest traceback）
        - div.error-box：头部聚合错误框，没有错误条目时兜底（如 hook 失败）

        Args:
            html_path: HTML 报告文件路径

        Returns:
            Dict: {
                "caseFailStep": str,   # 失败步骤名称，多个用逗号分隔
                "caseFailLog": str,    # 失败日志
                "failReason": str      # 失败原因，多个用逗号分隔
            }
        """
        # HTML 不存在
        if not html_path.exists():
            return {
                "caseFailStep": "",
                "caseFailLog": "",
                "failReason": "HTML日志不存在"
            }

        try:
            with open(html_path, 'r', encoding='utf-8') as f:
                soup = BeautifulSoup(f.read(), 'html.parser')

            failed_steps, error_reasons = self._parse_failed_rows(soup)
            full_error_log = self._parse_error_log(soup)

            # 没有失败的 AW 行时（用例直接 assert、hook 失败），原因退回完整报错
            if not error_reasons:
                error_reasons = self._parse_error_lines(soup) or self._first_line(full_error_log)
            if not failed_steps and not error_reasons:
                error_reasons = [self._NO_FAILURE_PARSED]
            if not full_error_log:
                full_error_log = "\n".join(error_reasons)

            return {
                "caseFailStep": self._join_steps(failed_steps),
                "caseFailLog": full_error_log,
                "failReason": ", ".join(error_reasons)
            }
        except Exception as e:
            logger.error(f"HTML 解析异常: {e}")
            return {
                "caseFailStep": "",
                "caseFailLog": "",
                "failReason": "HTML解析失败"
            }

    @staticmethod
    def _oneline(node) -> str:
        """节点内文本压成单行；节点为空返回空串。"""
        return re.sub(r"\s+", " ", node.get_text()).strip() if node else ""

    @classmethod
    def _parse_failed_rows(cls, soup) -> Tuple[List[str], List[str]]:
        """解析失败的原子操作行，返回 (失败步骤名, 错误信息)，按报告出现顺序去重。"""
        steps, reasons = [], []
        for row in soup.select("div.row.fail"):
            method = cls._oneline(row.select_one(".r-method"))
            if method and method not in steps:
                steps.append(method)

            # 详情是失败行紧跟的兄弟节点；先遇到下一行说明本行没有详情
            detail = None
            for sibling in row.next_siblings:
                if isinstance(sibling, Tag):
                    classes = sibling.get("class") or []
                    if "row" in classes:
                        break
                    if "row-detail" in classes:
                        detail = sibling
                        break

            err_box = detail.find("div", class_="err-box") if detail else None
            if err_box is None:
                continue
            # 失败类型徽章（如“文本未找到”）带在原因前面，文本前的符号去掉
            badge = re.sub(r"^\W+", "", cls._oneline(err_box.select_one(".type-badge")))
            message = cls._oneline(err_box.select_one(".v"))
            reason = f"{badge}: {message}" if badge and message else (badge or message)
            if reason and reason not in reasons:
                reasons.append(reason)
        return steps, reasons

    @staticmethod
    def _parse_error_log(soup) -> str:
        """用例完整报错：优先错误条目，没有时退回头部的聚合错误框。"""
        bodies = []
        for body in soup.select("div.error-entry .err-body"):
            text = body.get_text().strip()
            if text and text not in bodies:
                bodies.append(text)
        if bodies:
            return "\n\n".join(bodies)

        error_box = soup.select_one("div.error-box")
        return error_box.get_text().strip() if error_box else ""

    @staticmethod
    def _parse_error_lines(soup) -> List[str]:
        """完整报错里 pytest 标记的 E 行（真正的报错行），最多取前三行。"""
        lines = []
        for node in soup.select(".error-entry .ee, .error-box .ee"):
            line = re.sub(r"^\s*E\s*", "", node.get_text()).strip()
            if line and line not in lines:
                lines.append(line)
                if len(lines) == 3:
                    break
        return lines

    @staticmethod
    def _first_line(text: str) -> List[str]:
        """多行文本的第一个非空行；没有返回空列表。"""
        for line in text.splitlines():
            if line.strip():
                return [line.strip()]
        return []

    @staticmethod
    def _join_steps(steps: List[str]) -> str:
        """失败步骤用逗号连接；超过平台上限时丢弃放不下的整步，不截出半个步骤名。"""
        parts = []
        for step in steps:
            if len(", ".join([*parts, step])) > MAX_FAIL_STEP_LENGTH:
                break
            parts.append(step)
        if not parts and steps:
            return steps[0][:MAX_FAIL_STEP_LENGTH]
        return ", ".join(parts)


# 全局报告处理器实例
report_handler = ReportHandler()