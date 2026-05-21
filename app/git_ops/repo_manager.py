# app/git_ops/repo_manager.py
"""
Git 仓库操作模块
- clone 仓库
- pull 更新
- 分支切换（强制还原本地修改）
"""
import subprocess
import json
import shutil
from pathlib import Path
from typing import Tuple, Optional
from urllib.parse import urlparse
from app.config import config
from app.utils.logger import logger


class RepoManager:
    """Git 仓库管理器"""

    def __init__(self):
        self.work_dir = Path(config.git_work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def _run_git_command(self, cmd: list, cwd: Optional[Path] = None) -> Tuple[bool, str]:
        """执行 Git 命令"""
        # 在所有 git 命令前添加忽略证书验证的配置
        if cmd[0] == 'git':
            cmd = ['git', '-c', 'http.sslVerify=false'] + cmd[1:]

        # 针对 fetch 命令增加超时时间
        timeout = 300
        if 'fetch' in cmd:
            timeout = 600  # 大仓库 fetch 可能需要更长时间

        try:
            result = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout
            )
            if result.returncode != 0:
                logger.error(f"Git 命令失败: {cmd}, 错误: {result.stderr}")
                return False, result.stderr
            return True, result.stdout
        except subprocess.TimeoutExpired:
            logger.error(f"Git 命令超时: {cmd}")
            return False, "timeout"
        except Exception as e:
            logger.error(f"Git 命令异常: {cmd}, 错误: {e}")
            return False, str(e)

    def _clean_local_changes(self, repo_path: Path) -> Tuple[bool, str]:
        """
        清理所有本地修改状态
        处理：staged 文件、unmerged 文件、工作区修改、untracked 文件、测试报告目录
        返回: (成功标志, 错误信息)
        """
        # 检查是否有 unmerged 文件（合并冲突）
        success, status = self._run_git_command(
            ['git', 'status', '--porcelain'],
            cwd=repo_path
        )
        if success:
            # UU: unmerged, both modified（合并冲突）
            # AA: unmerged, both added
            # DD: unmerged, both deleted
            if 'UU' in status or 'AA' in status or 'DD' in status:
                logger.warning("检测到 unmerged 文件（合并冲突），中止合并")
                self._run_git_command(['git', 'merge', '--abort'], cwd=repo_path)

        # 强制重置到 HEAD，清理 tracked 文件的修改
        # 包括：staged 文件、工作区修改、unmerged 文件
        success, output = self._run_git_command(
            ['git', 'reset', '--hard', 'HEAD'],
            cwd=repo_path
        )
        if not success:
            logger.warning(f"重置本地修改失败: {output}")
            return False, output

        # 清理 untracked 文件和目录
        # -f: 强制清理
        # -d: 清理目录
        # 不使用 -x（保留 .gitignore 中指定的文件，如 .env、config.local 等）
        success, output = self._run_git_command(
            ['git', 'clean', '-fd'],
            cwd=repo_path
        )
        if not success:
            logger.warning(f"清理 untracked 文件失败: {output}")
            # 不影响整体流程，可能没有 untracked 文件

        # 专门清理测试报告目录（可能在 .gitignore 中被忽略）
        # report 目录通常包含测试生成的 HTML 报告
        report_dir = repo_path / 'report'
        if report_dir.exists():
            try:
                shutil.rmtree(report_dir)
                logger.info(f"已清理测试报告目录: {report_dir}")
            except Exception as e:
                logger.warning(f"清理测试报告目录失败: {e}")
                # 不影响整体流程

        logger.info("本地修改和测试报告已清理")
        return True, ""

    def _parse_repo_name(self, git_url: str) -> str:
        """从 git_url 解析仓库名"""
        # 处理 HTTPS URL
        if git_url.startswith('https://') or git_url.startswith('http://'):
            parsed = urlparse(git_url)
            path = parsed.path.rstrip('/')
            # 移除 .git 后缀
            if path.endswith('.git'):
                path = path[:-4]
            # 获取最后一部分作为仓库名
            return path.split('/')[-1]

        # 处理 SSH URL
        if git_url.startswith('git@'):
            path = git_url.split(':')[-1]
            if path.endswith('.git'):
                path = path[:-4]
            return path.split('/')[-1]

        # 默认处理
        return git_url.split('/')[-1].replace('.git', '')

    def prepare_repo(
        self,
        git_url: str,
        user_extend_content: str
    ) -> Tuple[bool, Path, str]:
        """
        准备 Git 仓库
        返回: (成功标志, 仓库路径, 错误信息)
        """
        repo_name = self._parse_repo_name(git_url)
        repo_path = self.work_dir / repo_name

        logger.info(f"准备仓库: {git_url}, 目标路径: {repo_path}")

        # 解析 exeParam 获取分支
        branch = config.git_default_branch
        try:
            extend_data = json.loads(user_extend_content)
            exe_param_str = extend_data.get('exeParam', '{}')
            exe_param = json.loads(exe_param_str)
            branch = exe_param.get('branch', config.git_default_branch)
        except Exception as e:
            logger.warning(f"解析 exeParam 失败: {e}, 使用默认分支")

        logger.info(f"目标分支: {branch}")

        # 检查仓库是否存在且远程地址匹配
        if repo_path.exists() and (repo_path / '.git').exists():
            success, current_remote = self._run_git_command(
                ['git', 'config', '--get', 'remote.origin.url'],
                cwd=repo_path
            )
            if success:
                current_remote = current_remote.strip()
                if current_remote != git_url:
                    logger.warning(f"远程地址变化: {current_remote} -> {git_url}, 删除旧仓库重建")
                    shutil.rmtree(repo_path)
                else:
                    logger.info(f"仓库已存在且远程地址匹配: {repo_path}")
            else:
                logger.warning(f"无法获取远程地址，删除重建: {repo_path}")
                shutil.rmtree(repo_path)

        # Clone 仓库（如果不存在）
        if not repo_path.exists():
            logger.info(f"仓库不存在，开始 clone: {git_url}")
            success, output = self._run_git_command(
                ['git', 'clone', git_url, str(repo_path)]
            )
            if not success:
                return False, repo_path, f"clone 失败: {output}"

        # 验证仓库目录有效
        git_dir = repo_path / '.git'
        if not git_dir.exists():
            return False, repo_path, "仓库目录无效"

        # 获取当前分支
        success, current_branch = self._run_git_command(
            ['git', 'branch', '--show-current'],
            cwd=repo_path
        )
        if success:
            current_branch = current_branch.strip()
            logger.info(f"当前分支: {current_branch}")

        # 检查是否需要切换分支
        if current_branch != branch:
            logger.info(f"切换分支: {current_branch} -> {branch}")

            # 先 fetch 确保获取所有远程分支
            logger.info("执行 git fetch --all 获取远程分支信息")
            self._run_git_command(['git', 'fetch', '--all'], cwd=repo_path)

            # 清理所有本地修改状态（staged、unmerged、modified）
            success, error = self._clean_local_changes(repo_path)
            if not success:
                logger.warning(f"清理本地修改失败: {error}")

            # 尝试切分支
            success, output = self._run_git_command(
                ['git', 'checkout', branch],
                cwd=repo_path
            )
            if not success:
                # 本地分支不存在，尝试从远程创建本地分支
                logger.info(f"本地分支不存在，尝试从远程创建: origin/{branch}")
                success, output = self._run_git_command(
                    ['git', 'checkout', '-b', branch, f'origin/{branch}'],
                    cwd=repo_path
                )
                if not success:
                    return False, repo_path, f"切换分支失败: {output}"

            logger.info(f"成功切换到分支: {branch}")

            # 强制重置到远程分支，确保本地分支与远程一致
            logger.info("强制重置到远程分支状态")
            success, output = self._run_git_command(
                ['git', 'reset', '--hard', f'origin/{branch}'],
                cwd=repo_path
            )
            if not success:
                logger.warning(f"重置到远程分支失败: {output}")

        # Pull 更新（可选，因为已经 reset 到远程分支）
        logger.info("执行 git pull")
        success, output = self._run_git_command(
            ['git', 'pull'],
            cwd=repo_path
        )
        if not success:
            logger.warning(f"pull 失败: {output}")
            # 不影响继续执行，可能已经是最新的

        logger.info(f"仓库准备完成: {repo_path}")
        return True, repo_path, ""


# 全局仓库管理器实例
repo_manager = RepoManager()