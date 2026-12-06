import datetime
import hashlib
import os
import re
import time
import requests

HEADERS = {'authorization': 'token ' + os.environ['ACCESS_TOKEN']}
USER_NAME = os.environ['USER_NAME']
SVG_FILE = 'hi.svg'
QUERY_COUNT = {
    'user_getter': 0,
    'follower_getter': 0,
    'graph_repos_stars': 0,
    'recursive_loc': 0,
    'loc_query': 0,
}


def simple_request(func_name, query, variables):
    request = requests.post(
        'https://api.github.com/graphql',
        json={'query': query, 'variables': variables},
        headers=HEADERS,
    )
    if request.status_code == 200:
        return request
    raise Exception(func_name, 'has failed with', request.status_code, request.text, QUERY_COUNT)


def graph_repos_stars(count_type, owner_affiliation, cursor=None):
    query_count('graph_repos_stars')
    query = '''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
        user(login: $login) {
            repositories(first: 100, after: $cursor, ownerAffiliations: $owner_affiliation) {
                totalCount
                edges {
                    node {
                        ... on Repository {
                            nameWithOwner
                            stargazers {
                                totalCount
                            }
                        }
                    }
                }
                pageInfo {
                    endCursor
                    hasNextPage
                }
            }
        }
    }'''
    variables = {'owner_affiliation': owner_affiliation, 'login': USER_NAME, 'cursor': cursor}
    request = simple_request(graph_repos_stars.__name__, query, variables)
    data = request.json()['data']['user']['repositories']
    if count_type == 'repos':
        return data['totalCount']
    if count_type == 'stars':
        return stars_counter(data['edges'])
    return 0


def recursive_loc(owner, repo_name, data, cache_comment, owner_id, addition_total=0, deletion_total=0, my_commits=0, cursor=None):
    query_count('recursive_loc')
    query = '''
    query ($repo_name: String!, $owner: String!, $cursor: String) {
        repository(name: $repo_name, owner: $owner) {
            defaultBranchRef {
                target {
                    ... on Commit {
                        history(first: 100, after: $cursor) {
                            edges {
                                node {
                                    ... on Commit {
                                        committedDate
                                        additions
                                        deletions
                                        author {
                                            user {
                                                id
                                            }
                                        }
                                    }
                                }
                            }
                            pageInfo {
                                endCursor
                                hasNextPage
                            }
                        }
                    }
                }
            }
        }
    }'''
    variables = {'repo_name': repo_name, 'owner': owner, 'cursor': cursor}
    request = requests.post(
        'https://api.github.com/graphql',
        json={'query': query, 'variables': variables},
        headers=HEADERS,
    )
    if request.status_code == 200:
        repo_data = request.json()['data']['repository']
        if repo_data and repo_data['defaultBranchRef'] is not None:
            history = repo_data['defaultBranchRef']['target']['history']
            return loc_counter_one_repo(
                owner, repo_name, data, cache_comment, owner_id,
                history, addition_total, deletion_total, my_commits
            )
        return 0, 0, 0
    force_close_file(data, cache_comment)
    if request.status_code == 403:
        raise Exception("Too many requests in a short amount of time! Hit GitHub's anti-abuse limit.")
    raise Exception('recursive_loc() has failed with', request.status_code, request.text, QUERY_COUNT)


def loc_counter_one_repo(owner, repo_name, data, cache_comment, owner_id, history, addition_total, deletion_total, my_commits):
    for edge in history['edges']:
        node = edge['node']
        author_user = (node.get('author') or {}).get('user') or {}
        if author_user.get('id') == owner_id:
            my_commits += 1
            addition_total += node.get('additions') or 0
            deletion_total += node.get('deletions') or 0

    if not history['edges'] or not history['pageInfo']['hasNextPage']:
        return addition_total, deletion_total, my_commits
    return recursive_loc(
        owner, repo_name, data, cache_comment, owner_id,
        addition_total, deletion_total, my_commits, history['pageInfo']['endCursor']
    )


def loc_query(owner_affiliation, owner_id, comment_size=0, force_cache=False, cursor=None, edges=None):
    if edges is None:
        edges = []
    query_count('loc_query')
    query = '''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
        user(login: $login) {
            repositories(first: 60, after: $cursor, ownerAffiliations: $owner_affiliation) {
                edges {
                    node {
                        ... on Repository {
                            nameWithOwner
                            defaultBranchRef {
                                target {
                                    ... on Commit {
                                        history {
                                            totalCount
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                pageInfo {
                    endCursor
                    hasNextPage
                }
            }
        }
    }'''
    variables = {'owner_affiliation': owner_affiliation, 'login': USER_NAME, 'cursor': cursor}
    request = simple_request(loc_query.__name__, query, variables)
    repos = request.json()['data']['user']['repositories']
    edges += repos['edges']
    if repos['pageInfo']['hasNextPage']:
        return loc_query(owner_affiliation, owner_id, comment_size, force_cache, repos['pageInfo']['endCursor'], edges)
    return cache_builder(edges, owner_id, comment_size, force_cache)


def get_cache_filename():
    os.makedirs('cache', exist_ok=True)
    return 'cache/' + hashlib.sha256(USER_NAME.encode('utf-8')).hexdigest() + '.txt'


def cache_builder(edges, owner_id, comment_size, force_cache, loc_add=0, loc_del=0):
    cached = True
    filename = get_cache_filename()
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            data = f.readlines()
    except FileNotFoundError:
        data = ['\n' for _ in range(comment_size)]
        with open(filename, 'w', encoding='utf-8') as f:
            f.writelines(data)

    if (len(data) - comment_size) != len(edges) or force_cache:
        cached = False
        flush_cache(edges, filename, comment_size)
        with open(filename, 'r', encoding='utf-8') as f:
            data = f.readlines()

    cache_comment = data[:comment_size]
    data = data[comment_size:]

    for index, edge in enumerate(edges):
        repo_node = edge.get('node') if edge else None
        if not repo_node or not repo_node.get('nameWithOwner'):
            continue
        expected_hash = hashlib.sha256(repo_node['nameWithOwner'].encode('utf-8')).hexdigest()
        parts = data[index].split() if index < len(data) else []
        repo_hash = parts[0] if parts else ''
        commit_count = parts[1] if len(parts) > 1 else '0'

        if repo_hash != expected_hash:
            repo_hash = expected_hash
            commit_count = '0'

        try:
            total_commits = repo_node['defaultBranchRef']['target']['history']['totalCount']
            if int(commit_count) != total_commits:
                owner, repo_name = repo_node['nameWithOwner'].split('/')
                adds, dels, my_commits = recursive_loc(owner, repo_name, data, cache_comment, owner_id)
                data[index] = f"{repo_hash} {total_commits} {my_commits} {adds} {dels}\n"
        except (TypeError, KeyError):
            data[index] = f"{repo_hash} 0 0 0 0\n"

    with open(filename, 'w', encoding='utf-8') as f:
        f.writelines(cache_comment)
        f.writelines(data)

    for line in data:
        loc = line.split()
        if len(loc) >= 5:
            loc_add += int(loc[3])
            loc_del += int(loc[4])

    return [loc_add, loc_del, loc_add - loc_del, cached]


def flush_cache(edges, filename, comment_size):
    with open(filename, 'r', encoding='utf-8') as f:
        header = f.readlines()[:comment_size] if comment_size > 0 else []
    with open(filename, 'w', encoding='utf-8') as f:
        f.writelines(header)
        for edge in edges:
            repo_node = edge.get('node') if edge else None
            if repo_node and repo_node.get('nameWithOwner'):
                repo_hash = hashlib.sha256(repo_node['nameWithOwner'].encode('utf-8')).hexdigest()
                f.write(f"{repo_hash} 0 0 0 0\n")


def force_close_file(data, cache_comment):
    filename = get_cache_filename()
    with open(filename, 'w', encoding='utf-8') as f:
        f.writelines(cache_comment)
        f.writelines(data)
    print('Partial cache saved to', filename)


def stars_counter(data):
    return sum(
        edge['node']['stargazers']['totalCount']
        for edge in data
        if edge and edge.get('node') and edge['node'].get('stargazers')
    )


def set_field(svg_text, element_id, new_text, length=0):
    if isinstance(new_text, int):
        new_text = f"{new_text:,}"
    new_text = str(new_text)

    svg_text = re.sub(
        rf'(<tspan\b[^>]*\bid="{element_id}"[^>]*>)[^<]*(</tspan>)',
        rf'\g<1>{new_text}\g<2>',
        svg_text,
    )

    just_len = max(0, length - len(new_text))
    if just_len <= 2:
        dot_map = {0: '', 1: ' ', 2: '. '}
        dot_string = dot_map[just_len]
    else:
        dot_string = ' ' + ('.' * just_len) + ' '

    svg_text = re.sub(
        rf'(<tspan\b[^>]*\bid="{element_id}_dots"[^>]*>)[^<]*(</tspan>)',
        rf'\g<1>{dot_string}\g<2>',
        svg_text,
    )
    return svg_text


def svg_overwrite(filename, commit_data, star_data, repo_data, contrib_data, follower_data, loc_data):
    if not os.path.exists(filename):
        print(f"{filename} not found; skipping SVG update.")
        return
    with open(filename, 'r', encoding='utf-8') as f:
        svg = f.read()

    svg = set_field(svg, 'commit_data', commit_data, 22)
    svg = set_field(svg, 'star_data', star_data, 14)
    svg = set_field(svg, 'repo_data', repo_data, 6)
    svg = set_field(svg, 'contrib_data', contrib_data)
    svg = set_field(svg, 'follower_data', follower_data, 10)
    svg = set_field(svg, 'loc_data', loc_data[2], 9)
    svg = set_field(svg, 'loc_add', loc_data[0])
    svg = set_field(svg, 'loc_del', loc_data[1], 7)

    with open(filename, 'w', encoding='utf-8') as f:
        f.write(svg)


def commit_counter(comment_size):
    total_commits = 0
    filename = get_cache_filename()
    with open(filename, 'r', encoding='utf-8') as f:
        data = f.readlines()[comment_size:]
    for line in data:
        parts = line.split()
        if len(parts) >= 3:
            total_commits += int(parts[2])
    return total_commits


def user_getter(username):
    query_count('user_getter')
    query = '''
    query($login: String!){
        user(login: $login) {
            id
            createdAt
        }
    }'''
    request = simple_request(user_getter.__name__, query, {'login': username})
    user = request.json()['data']['user']
    return user['id'], user['createdAt']


def follower_getter(username):
    query_count('follower_getter')
    query = '''
    query($login: String!){
        user(login: $login) {
            followers {
                totalCount
            }
        }
    }'''
    request = simple_request(follower_getter.__name__, query, {'login': username})
    return int(request.json()['data']['user']['followers']['totalCount'])


def query_count(funct_id):
    QUERY_COUNT[funct_id] += 1


def perf_counter(funct, *args):
    start = time.perf_counter()
    result = funct(*args)
    return result, time.perf_counter() - start


def formatter(query_type, difference):
    print('{:<23}'.format('   ' + query_type + ':'), sep='', end='')
    if difference > 1:
        print('{:>12}'.format(f"{difference:.4f} s "))
    else:
        print('{:>12}'.format(f"{difference * 1000:.4f} ms"))


if __name__ == '__main__':
    print('Calculation times:')
    (owner_id, _acc_date), user_time = perf_counter(user_getter, USER_NAME)
    formatter('account data', user_time)

    total_loc, loc_time = perf_counter(loc_query, ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'], owner_id, 7)
    formatter('LOC (cached)', loc_time) if total_loc[-1] else formatter('LOC (no cache)', loc_time)

    commit_data, commit_time = perf_counter(commit_counter, 7)
    star_data, star_time = perf_counter(graph_repos_stars, 'stars', ['OWNER'])
    repo_data, repo_time = perf_counter(graph_repos_stars, 'repos', ['OWNER'])
    contrib_data, contrib_time = perf_counter(graph_repos_stars, 'repos', ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'])
    follower_data, follower_time = perf_counter(follower_getter, USER_NAME)

    loc_stats = [f"{val:,}" for val in total_loc[:-1]]

    svg_overwrite(SVG_FILE, commit_data, star_data, repo_data, contrib_data, follower_data, loc_stats)

    total_time = user_time + loc_time + commit_time + star_time + repo_time + contrib_time + follower_time
    print(f"Total function time: {total_time:.4f} s")
    print('Total GitHub GraphQL API calls:', sum(QUERY_COUNT.values()))
    for funct_name, count in QUERY_COUNT.items():
        print('{:<28}'.format('   ' + funct_name + ':'), '{:>6}'.format(count))