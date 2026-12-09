def caminhos():
    visited = []
    n = int(input())
    while n != 0:
        if n not in visited:
            visited.append(n)
        elif n in visited:
            m = visited.pop()
            while m != n:
                m = visited.pop()
            visited.append(n)
        n = int(input())
    return imprime(visited)

def imprime(visited):
    for i in range(len(visited) - 1):
        print(visited[i])
    return visited[i + 1]
print(caminhos())
