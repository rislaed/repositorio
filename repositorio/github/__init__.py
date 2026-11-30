from github import Github, Auth, enable_console_debug_logging


def create_github_client(debug: bool = False) -> Github:
	from ..consts import GITHUB_BOT_TOKEN
	if not GITHUB_BOT_TOKEN:
		raise ValueError("GitHub token not found. Set REPOSITORIO_GITHUB_TOKEN env var.")
	client = Github(auth=Auth.Token(GITHUB_BOT_TOKEN))
	if debug:
		enable_console_debug_logging()
	return client
