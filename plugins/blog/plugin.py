"""Blog plugin implementation"""
from typing import List, Dict, Any, Optional
import time
import json

from app.plugin import Plugin, PluginContext, MCPTool, MCPResource, MCPPrompt, Route
from starlette.responses import HTMLResponse
from app.log import get_logger

log = get_logger("blog")


class BlogPlugin(Plugin):
    """Blog plugin - proof of concept"""
    
    @property
    def name(self) -> str:
        return "blog"
    
    @property
    def version(self) -> str:
        return "0.1.0"
    
    async def init(self, ctx: PluginContext) -> None:
        """Initialize blog plugin"""
        self.engine = ctx.engine
        self.config = ctx.config
        self.ctx = ctx  # 保存 ctx 以便获取其他 plugin
        self._ctx = ctx  # 供基类鉴权方法使用
        
        # Create blog-specific tables if needed
        # (blog_posts table is dedicated to blog)
    
    def routes(self) -> List[Route]:
        """HTTP routes"""
        return [
            Route("/blog/new", "GET", self.new_post_page, "blog.new_post"),
            Route("/blog/edit/{post_id}", "GET", self.edit_post_page, "blog.edit_post"),
            Route("/blog/posts", "GET", self.list_posts, "blog.list_posts"),
            Route("/blog/posts", "POST", self.create_post_api, "blog.create_post"),
            Route("/blog/view/{post_id}", "GET", self.get_post_page, "blog.view_post"),
            Route("/blog/posts/{post_id}", "GET", self.get_post_api, "blog.get_post"),
            Route("/blog/posts/{post_id}", "PUT", self.update_post_api, "blog.update_post"),
            Route("/blog/posts/{post_id}", "DELETE", self.delete_post_api, "blog.delete_post"),
            Route("/blog/search", "GET", self.search_posts_api, "blog.search_posts"),
        ]
    
    def mcp_tools(self) -> List[MCPTool]:
        """MCP tools"""
        return [
            MCPTool(
                name="create_post",
                description="Create a blog post",
                input_schema={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Post title"},
                        "content": {"type": "string", "description": "Post content (Markdown)"},
                        "status": {"type": "string", "enum": ["draft", "published"], "default": "published"},
                        "tags": {"type": "array", "items": {"type": "string"}}
                    },
                    "required": ["title", "content"]
                },
                handler=self.create_post
            ),
            MCPTool(
                name="search_posts",
                description="Search blog posts",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search keywords"},
                        "tag": {"type": "string", "description": "Filter by tag"},
                        "status": {"type": "string", "enum": ["draft", "published"]},
                        "limit": {"type": "integer", "default": 10}
                    }
                },
                handler=self.search_posts
            ),
            MCPTool(
                name="update_post",
                description="Update a blog post",
                input_schema={
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer", "description": "Post ID"},
                        "title": {"type": "string"},
                        "content": {"type": "string"},
                        "status": {"type": "string", "enum": ["draft", "published"]}
                    },
                    "required": ["id"]
                },
                handler=self.update_post
            ),
            MCPTool(
                name="delete_post",
                description="Delete a blog post",
                input_schema={
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer", "description": "Post ID"}
                    },
                    "required": ["id"]
                },
                handler=self.delete_post_mcp
            ),
        ]
    
    def mcp_resources(self) -> List[MCPResource]:
        """MCP resources"""
        return [
            MCPResource(
                uri="blog://posts",
                name="All blog posts",
                mime_type="application/json",
                handler=self.list_all_posts
            ),
            MCPResource(
                uri="blog://posts/{id}",
                name="Post detail",
                mime_type="text/markdown",
                handler=self.get_post_resource
            ),
        ]
    
    def mcp_prompts(self) -> List[MCPPrompt]:
        """MCP prompts"""
        return [
            MCPPrompt(
                name="blog-writing-template",
                description="Blog writing template",
                template="""Write a blog post about: {{topic}}

Target audience: {{audience}}
Style: {{style}}

Requirements:
1. Engaging title
2. Clear structure with intro, body, conclusion
3. Use Markdown format
4. Include code examples if relevant
""",
                arguments=[
                    {"name": "topic", "description": "Article topic", "required": True},
                    {"name": "audience", "description": "Target audience", "required": False},
                    {"name": "style", "description": "Writing style", "required": False}
                ]
            ),
        ]
    
    # Core methods
    async def create_post(
        self,
        title: str,
        content: str,
        status: str = "published",
        tags: Optional[List[str]] = None,
        author_id: Optional[int] = None,
        mcp_token: str = None
    ) -> Dict[str, Any]:
        """Create a blog post"""
        # 如果提供了 MCP token，验证并获取用户
        if mcp_token:
            user = await self.get_current_user_mcp(mcp_token)
            if user:
                author_id = user["id"]
            else:
                return {"error": "无效的 MCP Token"}

        if not author_id:
            return {"error": "未登录，无法创建文章"}

        now = int(time.time())

        data = {
            "author_id": author_id,
            "title": title,
            "body": content,
            "status": status,
            "tags": json.dumps(tags or [], ensure_ascii=False),
            "created_at": now,
            "updated_at": now
        }

        record_id = await self.engine.put("blog_posts", 0, data)

        return {
            "id": record_id,
            "title": title,
            "status": status,
            "created_at": now
        }

    async def mcp_call(self, tool_name: str, arguments: Dict, mcp_token: str = None) -> Any:
        """MCP 调用入口，处理认证"""
        if tool_name == "create_post":
            return await self.create_post(mcp_token=mcp_token, **arguments)
        elif tool_name == "search_posts":
            return await self.search_posts(**arguments)
        elif tool_name == "update_post":
            # 更新需要验证权限
            if mcp_token:
                user = await self.get_current_user_mcp(mcp_token)
                if user:
                    # 检查是否是作者或管理员
                    post = await self.engine.get("blog_posts", arguments.get("id"))
                    if post and (post.get("author_id") == user["id"] or user.get("role") == "admin"):
                        return await self.update_post(**arguments)
                    return {"error": "无权修改此文章"}
                return {"error": "无效的 MCP Token"}
            return {"error": "需要 MCP Token 进行认证"}
        elif tool_name == "delete_post":
            if mcp_token:
                user = await self.get_current_user_mcp(mcp_token)
                if user:
                    post = await self.engine.get("blog_posts", arguments.get("id"))
                    if post and (post.get("author_id") == user["id"] or user.get("role") == "admin"):
                        return await self.delete_post_mcp(**arguments)
                    return {"error": "无权删除此文章"}
                return {"error": "无效的 MCP Token"}
            return {"error": "需要 MCP Token 进行认证"}
        else:
            raise ValueError(f"Unknown tool: {tool_name}")
    
    async def search_posts(
        self,
        query: Optional[str] = None,
        tag: Optional[str] = None,
        status: Optional[str] = None,
        author_id: Optional[int] = None,
        limit: int = 10,
        offset: int = 0
    ) -> List[Dict[str, Any]]:
        """Search blog posts"""
        conditions = []
        params = []

        if query:
            # Use FTS for full-text search
            # 必须限定 c.id：主查询 LEFT JOIN users，users 也有 id 列，裸 id 会触发 "ambiguous column name: id"
            conditions.append("c.id IN (SELECT rowid FROM blog_posts_fts WHERE blog_posts_fts MATCH ?)")
            params.append(query)

        if tag:
            conditions.append("tags LIKE ?")
            params.append(f'%"{tag}"%')

        if status:
            conditions.append("status = ?")
            params.append(status)

        if author_id is not None:
            conditions.append("c.author_id = ?")
            params.append(author_id)
        
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"""
            SELECT 
                c.*,
                COALESCE(u.nickname, u.display_name, u.username) as author_name,
                u.avatar as author_avatar
            FROM blog_posts c
            LEFT JOIN users u ON c.author_id = u.id
            {where_clause}
            ORDER BY c.created_at DESC
            LIMIT ? OFFSET ?
        """
        params.append(limit)
        params.append(offset)
        
        rows = await self.engine.fetchall(sql, tuple(params))
        
        # Parse tags JSON
        for row in rows:
            if row.get("tags"):
                try:
                    row["tags"] = json.loads(row["tags"])
                except (json.JSONDecodeError, TypeError):
                    pass
            # 确保作者信息存在
            if not row.get("author_name"):
                row["author_name"] = "匿名"
        
        return rows
    
    async def count_posts(
        self,
        query: Optional[str] = None,
        tag: Optional[str] = None,
        status: Optional[str] = None
    ) -> int:
        """Count blog posts matching filters"""
        conditions = []
        params = []
        
        if query:
            conditions.append("id IN (SELECT rowid FROM blog_posts_fts WHERE blog_posts_fts MATCH ?)")
            params.append(query)
        if tag:
            conditions.append("tags LIKE ?")
            params.append(f'%"{tag}"%')
        if status:
            conditions.append("status = ?")
            params.append(status)
        
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"SELECT COUNT(*) as cnt FROM blog_posts c {where_clause}"
        row = await self.engine.fetchone(sql, tuple(params))
        return row["cnt"] if row else 0

    async def search_fts(self, query: str, limit: int = 20) -> list:
        """FTS5 全文搜索，返回带高亮的结果（用于全局搜索）"""
        # FTS5 MATCH 搜索
        try:
            # 使用 FTS5 搜索
            rows = await self.engine.fetchall(
                """SELECT b.id, b.title, b.body, b.author_id, b.created_at,
                          COALESCE(u.nickname, u.display_name, u.username) as author_name
                   FROM blog_posts b
                   LEFT JOIN users u ON b.author_id = u.id
                   WHERE b.status = 'published'
                     AND b.id IN (
                       SELECT rowid FROM blog_posts_fts
                       WHERE blog_posts_fts MATCH ?
                     )
                   ORDER BY b.created_at DESC
                   LIMIT ?""",
                (query, limit)
            )
        except Exception as e:
            # FTS5 失败时回退到 LIKE 搜索
            rows = await self.engine.fetchall(
                """SELECT b.id, b.title, b.body, b.author_id, b.created_at,
                          COALESCE(u.nickname, u.display_name, u.username) as author_name
                   FROM blog_posts b
                   LEFT JOIN users u ON b.author_id = u.id
                   WHERE b.status = 'published'
                     AND (b.title LIKE ? OR b.body LIKE ?)
                   ORDER BY b.created_at DESC
                   LIMIT ?""",
                (f"%{query}%", f"%{query}%", limit)
            )

        results = []
        for row in rows:
            # 高亮标题
            title = self._highlight_text(row["title"], query, max_len=100)
            # 高亮摘要
            excerpt = self._highlight_text(row["body"], query, max_len=200)

            results.append({
                "id": row["id"],
                "title": title,
                "excerpt": excerpt,
                "author_name": row.get("author_name") or "匿名",
                "created_at": row["created_at"]
            })

        return results

    def _highlight_text(self, text: str, query: str, max_len: int = 200) -> str:
        """生成带高亮的文本片段"""
        from app.utils import highlight_excerpt
        return highlight_excerpt(text, query, max_len)
    
    async def search_posts_paginated(
        self,
        page: int = 1,
        per_page: int = 10,
        **kwargs
    ) -> Dict[str, Any]:
        """Search posts with pagination info"""
        offset = (page - 1) * per_page
        posts = await self.search_posts(limit=per_page + 1, offset=offset, **kwargs)
        has_more = len(posts) > per_page
        posts = posts[:per_page]
        total = await self.count_posts(**kwargs)
        total_pages = max(1, (total + per_page - 1) // per_page)
        
        return {
            "posts": posts,
            "pagination": {
                "current": page,
                "total": total_pages,
                "has_prev": page > 1,
                "has_next": has_more,
                "prev": page - 1 if page > 1 else None,
                "next": page + 1 if has_more else None,
            }
        }

    async def update_post(
        self,
        id: int,
        title: Optional[str] = None,
        content: Optional[str] = None,
        status: Optional[str] = None,
        tags: Optional[Any] = None
    ) -> Dict[str, Any]:
        """Update a blog post"""
        existing = await self.engine.get("blog_posts", id)
        if not existing:
            return {"error": "Post not found"}
        
        if title is not None:
            existing["title"] = title
        if content is not None:
            existing["body"] = content
        if status is not None:
            existing["status"] = status
        if tags is not None:
            if isinstance(tags, list):
                existing["tags"] = json.dumps(tags, ensure_ascii=False)
            elif isinstance(tags, str):
                existing["tags"] = tags
        
        existing["updated_at"] = int(time.time())
        
        await self.engine.put("blog_posts", id, existing)
        
        return {"id": id, "updated": True}
    
    async def delete_post_mcp(self, id: int) -> Dict[str, Any]:
        """Delete a blog post (MCP handler)"""
        await self.engine.delete("blog_posts", id)
        return {"id": id, "deleted": True}
    
    async def list_all_posts(self) -> str:
        """List all posts (MCP resource)"""
        posts = await self.search_posts(limit=100)
        return json.dumps(posts, ensure_ascii=False, indent=2)
    
    async def get_post_resource(self, id: int) -> str:
        """Get post as markdown (MCP resource)"""
        post = await self.engine.get("blog_posts", id)
        if not post:
            return "# Post not found"
        
        return f"""# {post['title']}

**Status:** {post['status']}  
**Created:** {post['created_at']}

---

{post['body']}
"""
    
    # HTTP API handlers (FastAPI style)
    async def list_posts(self, author_id: Optional[int] = None, status: Optional[str] = None, limit: int = 20, offset: int = 0, **kwargs):
        """List posts API"""
        return await self.search_posts(author_id=author_id, status=status, limit=limit, offset=offset)
    
    async def new_post_page(self, request):
        """新建博客页面"""
        html = await self.ctx.template_engine.render("new.html", {
            "nav_page": "blog",
            "is_edit": False,
            "post": {}
        })
        return HTMLResponse(content=html)
    
    async def get_post_page(self, request, **kwargs):
        """博客详情页面（HTML）"""
        post_id = int(kwargs.get("post_id", 0))
        rows = await self.engine.fetchall(
            """SELECT p.*, COALESCE(u.nickname, u.display_name, u.username) as author_name,
                       u.avatar as author_avatar
                FROM blog_posts p
                LEFT JOIN users u ON p.author_id = u.id
                WHERE p.id = ?""",
            (post_id,)
        )
        if not rows:
            return self.error_html("文章不存在", 404)

        post = rows[0]

        # 解析 tags
        if post.get("tags"):
            try:
                post["tags"] = json.loads(post["tags"])
            except (json.JSONDecodeError, TypeError):
                post["tags"] = []

        # 作者信息兜底
        if not post.get("author_name"):
            post["author_name"] = "匿名"
        
        # 获取当前用户（用于判断是否显示编辑按钮）
        current_user = await self.get_current_user(request)
        
        
        html = await self.ctx.template_engine.render("post.html", {
            "nav_page": "blog",
            "post": post,
            "current_user": current_user
        })
        return HTMLResponse(content=html)
    
    async def edit_post_page(self, request, **kwargs):
        """编辑博客页面"""
        
        # 检查登录
        current_user = await self.get_current_user(request)
        
        if not current_user:
            return RedirectResponse(url="/login", status_code=302)
        
        # 获取博客内容
        post_id = int(kwargs.get("post_id", 0))
        post = await self.engine.get("blog_posts", post_id)
        if not post:
            return self.error_html("文章不存在", 404)
        
        # 权限检查：作者或管理员
        is_author = post.get("author_id") == current_user["id"]
        is_admin = current_user.get("role") == "admin"
        if not is_author and not is_admin:
            return self.error_html("无权编辑此文章", 403)
        
        # 解析 tags
        if post.get("tags"):
            try:
                post["tags"] = json.loads(post["tags"])
            except (json.JSONDecodeError, TypeError):
                post["tags"] = []
        
        html = await self.ctx.template_engine.render("new.html", {
            "nav_page": "blog",
            "post": post,  # 预填充数据
            "is_edit": True
        })
        return HTMLResponse(content=html)
    
    async def create_post_api(self, request, **kwargs):
        """Create post API"""
        # 解析请求体
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
        else:
            body = await request.form()
        
        title = body.get("title", "").strip() if isinstance(body.get("title"), str) else body.get("title", "")
        content = body.get("body", body.get("content", "")).strip() if isinstance(body.get("body") or body.get("content"), str) else body.get("body", body.get("content", ""))
        status = body.get("status", "published")
        tags = body.get("tags", [])
        
        if not title or not content:
            return self.error_json("标题和内容不能为空")
        
        # 获取当前用户
        user = await self.get_current_user(request)
        if not user:
            return self.error_json("未登录，无法创建文章", 401)
        author_id = user["id"]

        return await self.create_post(
            title=title,
            content=content,
            status=status,
            tags=tags if isinstance(tags, list) else [],
            author_id=author_id
        )
    
    async def get_post_api(self, post_id: int, **kwargs):
        """Get post API"""
        post = await self.engine.get("blog_posts", post_id)
        if not post:
            return None
            
        # 解析 tags
        if post.get("tags"):
            try:
                post["tags"] = json.loads(post["tags"])
            except (json.JSONDecodeError, TypeError):
                pass
        
        # 获取作者信息
        if post.get("author_id"):
            user = await self.engine.get("users", post["author_id"])
            if user:
                post["author_name"] = user.get("nickname") or user.get("display_name") or user.get("username", "匿名")
                post["author_avatar"] = user.get("avatar")
            else:
                post["author_name"] = "匿名"
        else:
            post["author_name"] = "匿名"
            
        return post
    
    async def update_post_api(self, post_id: int, request=None, **kwargs):
        """Update post API"""
        # 解析请求体，兼容 body/content 字段名
        data = kwargs
        if request:
            content_type = request.headers.get("content-type", "")
            if "application/json" in content_type:
                try:
                    body = await request.json()
                    data = body
                except Exception as e:
                    log.debug(f"Failed to parse request JSON: {e}")

        title = data.get("title")
        content = data.get("body", data.get("content"))
        status = data.get("status")
        tags = data.get("tags")

        return await self.update_post(id=post_id, title=title, content=content, status=status, tags=tags)
    
    async def delete_post_api(self, post_id: int, request=None, **kwargs):
        """Delete post API"""
        # 鉴权：检查用户是否登录
        user = await self.get_current_user(request)
        if not user:
            return self.error_json("请先登录", 401)
        
        # 获取文章，检查权限
        post = await self.engine.get("blog_posts", post_id)
        if not post:
            return self.error_json("文章不存在", 404)
        
        # 只有作者或管理员可以删除
        if post.get("author_id") != user["id"] and user.get("role") != "admin":
            return self.error_json("无权删除此文章", 403)
        
        await self.engine.delete("blog_posts", post_id)
        return {"deleted": True}
    
    async def search_posts_api(self, query: Optional[str] = None, tag: Optional[str] = None, status: Optional[str] = None, limit: int = 10, **kwargs):
        """Search posts API"""
        return await self.search_posts(query=query, tag=tag, status=status, limit=limit)
