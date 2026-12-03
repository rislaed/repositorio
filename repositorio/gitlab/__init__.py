from gitlab import Gitlab


def create_gitlab_client(debug: bool = False) -> Gitlab:
	from ..consts import GITLAB_BOT_TOKEN, GITLAB_URL
	if not GITLAB_BOT_TOKEN:
		raise ValueError("GitLab token not found. Set REPOSITORIO_GITLAB_TOKEN env var.")
	client = Gitlab(GITLAB_URL, private_token=GITLAB_BOT_TOKEN)
	if debug:
		client.enable_debug(mask_credentials=True)
	return client
